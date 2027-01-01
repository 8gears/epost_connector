"""One-way sync: ePost letterbox -> `ePost Letter` rows.

ePost is the source of truth. Rows here are copies, keyed on the ePost letter
id, so re-running converges instead of duplicating. Nothing is ever written back
to ePost (see `client.py` for the read-only contract).
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import Any

import frappe
from frappe.utils import cint, now_datetime
from frappe.utils.background_jobs import is_job_enqueued
from frappe.utils.data import convert_utc_to_system_timezone

from epost_connector.epost.client import ePostClient
from epost_connector.epost.exceptions import ePostError, ePostPaginationLimit

DOCTYPE = "ePost Letter"

#: Status only ever moves forward. The terminal ones are left alone by the
#: sync: it refreshes their ePost metadata but not their pipeline state.
STATUS_RANK = {
	"New": 0,
	"Downloaded": 1,
	"Waiting for Supplier": 2,
	"Needs Review": 2,
	"Drafted": 3,
	"Not Bookable": 3,
	"Duplicate": 3,
	"Ignored": 3,
	"Linked": 3,
	"Done": 3,
}
#: Closed by a person outside the pipeline (`inbox/closing.py`). Not even a
#: forced run reopens them; only their own undo does.
CLOSED_BY_PERSON = {"Linked", "Done"}
TERMINAL_STATUSES = {"Drafted", "Not Bookable", "Duplicate", "Ignored"} | CLOSED_BY_PERSON


def scheduled_sync() -> dict | None:
	"""Hourly entry point registered in hooks.py."""
	if not frappe.db.get_single_value("ePost Settings", "enabled"):
		return None
	return sync_letters()


def sync_letters() -> dict:
	"""Pull every inbox letter, download PDFs, run extraction."""
	return LetterSync().run()


#: One id for every sync, so Frappe's own duplicate-job check can see that a
#: second one is the same work. A per-press random id made every enqueue unique
#: and defeated it, which let a button press run alongside the hourly job: both
#: read the same letter, both find no File on it, and both attach one.
SYNC_JOB_ID = "epost-sync"


@frappe.whitelist()
def run_sync_now() -> dict:
	"""Desk button: enqueue a sync so the request returns immediately."""
	frappe.only_for(("System Manager", "Accounts Manager"))

	# `is_job_enqueued` sees jobs still waiting in the queue, not one a worker
	# has already picked up — Frappe drops the id from the queued set the moment
	# execution starts. So this closes repeated button presses, and a press
	# landing in the middle of the hourly run can still overlap it.
	#
	# That residual is deliberate, not merely unfinished. It costs one duplicate
	# File row, against bytes Frappe has already deduplicated on content_hash,
	# on a letter row the primary key protects: nothing is lost and nothing is
	# double-booked. A lock inside `sync_letters` would buy that back at the
	# price of a worse failure — a worker killed mid-sync leaves the lock held
	# and syncing stops silently until somebody notices the Sync Log went quiet.
	# For a read-only copier that is the wrong trade.
	#
	# If it ever must close: TTL shorter than the hourly cadence so a dead worker
	# self-heals, release in a `finally`, and write a Sync Log row when the lock
	# is refused so a stuck lock is visible rather than silent. Not a naive
	# `setnx`, which has none of those three.
	if is_job_enqueued(SYNC_JOB_ID):
		return {"job_id": SYNC_JOB_ID, "already_running": True}

	job = frappe.enqueue(
		"epost_connector.epost.sync.sync_letters",
		queue="long",
		timeout=1800,
		job_id=SYNC_JOB_ID,
		deduplicate=True,
	)
	return {"job_id": getattr(job, "id", None), "already_running": False}


@frappe.whitelist()
def reconcile() -> dict:
	"""Compare the ePost letterbox against the `ePost Letter` table.

	Run from the shell with:
	    bench --site <site> execute epost_connector.epost.sync.reconcile
	"""
	frappe.only_for(("System Manager", "Accounts Manager"))

	client = ePostClient.from_settings()
	remote_ids: set[str] = set()
	truncated = None

	try:
		for payload in client.iter_letters():
			if payload.get("id"):
				remote_ids.add(str(payload["id"]))
	except ePostPaginationLimit as exc:
		# Report the ceiling instead of silently comparing against a partial
		# listing, which would invent a clean diff out of missing data.
		truncated = str(exc)

	local_ids = set(frappe.get_all(DOCTYPE, pluck="letter_id"))
	missing = sorted(remote_ids - local_ids)
	extra = sorted(local_ids - remote_ids)

	return {
		"epost_letters": len(remote_ids),
		"erpnext_letters": len(local_ids),
		"in_both": len(remote_ids & local_ids),
		"missing_in_erpnext": missing,
		"missing_in_erpnext_count": len(missing),
		"extra_in_erpnext": extra,
		"extra_in_erpnext_count": len(extra),
		"listing_truncated": truncated,
		"in_sync": not missing and not extra and not truncated,
	}


class LetterSync:
	"""One sync run, recorded as one `ePost Sync Log` row."""

	def __init__(self, client: ePostClient | None = None) -> None:
		self.settings = frappe.get_cached_doc("ePost Settings")
		self.client = client or ePostClient.from_settings(self.settings)
		self.errors: list[str] = []
		self.seen = 0
		self.created = 0
		self.downloaded = 0
		self.analyzed = 0

	def run(self) -> dict:
		log = self._start_log()
		try:
			for payload in self.client.iter_letters():
				self.seen += 1
				self._sync_one(payload)
		except ePostPaginationLimit as exc:
			# The letters inside the window were still synced, so this is a
			# partial run with a known ceiling, not a failure.
			self.errors.append(str(exc))
			return self._finish(log, "Partial")
		except ePostError as exc:
			self.errors.append(f"Sync aborted: {exc}")
			return self._finish(log, "Failed")
		except Exception as exc:
			self.errors.append(f"Sync aborted: {exc}")
			frappe.log_error(title="ePost sync failed", message=frappe.get_traceback())
			return self._finish(log, "Failed")

		return self._finish(log, "Partial" if self.errors else "Success")

	def _sync_one(self, payload: dict) -> None:
		letter_id = str(payload.get("id") or "").strip()
		if not letter_id:
			self.errors.append(f"Letter without an id skipped: {frappe.as_json(payload)[:200]}")
			return

		# Metadata, content and extraction are committed separately. A letter
		# whose PDF the gateway will not serve is still worth having as a row
		# with the reason on it, and a downloaded PDF is worth keeping even when
		# the extractor that ran next threw — sharing one savepoint would roll
		# the download back and the next run would repeat it, forever.
		ok, letter = self._guarded(letter_id, lambda: self._upsert(letter_id, payload))
		if not ok or letter.status in TERMINAL_STATUSES:
			return

		ok, _ = self._guarded(letter_id, lambda: self.download(letter))
		if not ok:
			return

		self._guarded(letter_id, lambda: self._analyze(letter))

	def _guarded(self, letter_id: str, action) -> tuple[bool, Any]:
		"""Run `action` in its own savepoint. One bad letter costs one letter.

		Returns `(completed, result)`. The flag is separate from the result
		because an action that legitimately returns `None` must not read as a
		failure.
		"""
		savepoint = f"epost_{frappe.generate_hash(length=8)}"
		frappe.db.savepoint(savepoint)
		try:
			result = action()
			frappe.db.commit()
			return True, result
		except Exception as exc:
			frappe.db.rollback(save_point=savepoint)
			self.errors.append(f"{letter_id}: {exc}")
			self._record_letter_error(letter_id, exc)
			return False, None

	def _upsert(self, letter_id: str, payload: dict):
		values = self._metadata(payload)
		name = frappe.db.get_value(DOCTYPE, {"letter_id": letter_id}, "name")

		if not name:
			letter = frappe.get_doc({"doctype": DOCTYPE, "letter_id": letter_id, "status": "New", **values})
			letter.insert(ignore_permissions=True)
			self.created += 1
			return letter

		letter = frappe.get_doc(DOCTYPE, name)
		for field, value in values.items():
			letter.set(field, value)
		if letter.sync_error:
			letter.sync_error = None
		letter.save(ignore_permissions=True)
		return letter

	def download(self, letter) -> None:
		"""Fetch the PDF unless this letter already has one on disk."""
		if letter.file and frappe.db.exists("File", {"file_url": letter.file}):
			return

		content = self.client.get_letter_content(letter.letter_id)
		file_doc = self._attach(letter, self._pdf_filename(letter), content)

		# Re-read before writing. Frappe 16 does *not* write `attached_to_field`
		# back onto the parent — measured, and pinned by a test — so this is not
		# the TimestampMismatchError guard it was thought to be. It stays because
		# inserting a File runs hooks this app does not control, and any of them
		# touching the letter would make the in-memory copy stale; the cost is
		# one read per downloaded letter, once.
		letter.reload()

		letter.file = file_doc.file_url
		letter.content_sha256 = hashlib.sha256(content).hexdigest()
		self._advance(letter, "Downloaded")
		letter.save(ignore_permissions=True)
		self.downloaded += 1

		self._download_thumbnail(letter)

	def _download_thumbnail(self, letter) -> None:
		"""Attach the preview image, or give up quietly.

		Every failure is swallowed, not just the ones from ePost. The bytes go
		into an Attach Image field, so Frappe hands them to an image library
		that raises on anything it cannot decode — an error page served with
		200, a truncated JPEG, a format it was not built with. Letting that out
		would roll the caller's savepoint back and take the letter's *PDF* with
		it, on every run, over a picture nothing depends on.
		"""
		if letter.thumbnail:
			return

		# Its own savepoint, so a File row that was inserted before the image
		# library rejected its contents does not survive as a half-attachment.
		savepoint = f"epost_thumb_{frappe.generate_hash(length=8)}"
		frappe.db.savepoint(savepoint)
		try:
			content = self.client.get_letter_thumbnail(letter.letter_id)
			if not content:
				return
			file_doc = self._attach(
				letter, f"{_safe_name(letter.letter_id)}-thumb.jpg", content, field="thumbnail"
			)
			letter.db_set("thumbnail", file_doc.file_url, update_modified=False)
		except Exception:
			frappe.db.rollback(save_point=savepoint)
			frappe.log_error(
				title=f"ePost thumbnail skipped for {letter.letter_id}", message=frappe.get_traceback()
			)

	def _analyze(self, letter) -> None:
		from epost_connector.inbox.process import process_letter

		if letter.status == "Downloaded" and process_letter(letter):
			self.analyzed += 1

	@staticmethod
	def _attach(letter, filename: str, content: bytes, field: str = "file"):
		return frappe.get_doc(
			{
				"doctype": "File",
				"file_name": filename,
				"attached_to_doctype": DOCTYPE,
				"attached_to_name": letter.name,
				"attached_to_field": field,
				"is_private": 1,
				"content": content,
			}
		).insert(ignore_permissions=True)

	@staticmethod
	def _pdf_filename(letter) -> str:
		"""Derive a file name from the letter id and title, never from raw
		service strings: a value shaped like `../..` would otherwise decide
		where the file lands."""
		stem = _safe_name(letter.letter_id)
		title = _safe_name(letter.title)[:60].strip("_")
		return f"{stem}-{title}.pdf" if title else f"{stem}.pdf"

	@staticmethod
	def _advance(letter, status: str) -> None:
		if STATUS_RANK.get(status, 0) > STATUS_RANK.get(letter.status, 0):
			letter.status = status

	def _metadata(self, payload: dict) -> dict:
		return _clamp_to_columns(
			{
				"title": payload.get("letterTitle") or payload.get("fileName") or payload.get("id"),
				"sender_name": self._sender_name(payload),
				"received_at": _parse_datetime(payload.get("receivedDateTime")),
				"document_types": _document_types(payload),
				"epost_status": payload.get("readStatus"),
				"letter_type": payload.get("letterType"),
				"raw_metadata": frappe.as_json(payload),
			}
		)

	@staticmethod
	def _sender_name(payload: dict) -> str | None:
		# The `Letter` schema (spec:16524) has no sender-name field. `description`
		# is what actually carries it ("Invoice from <sender>"); `senderName` is
		# read in case the live API returns more than it documents, and the
		# participant id is the last resort so the column is never blank.
		return (
			payload.get("description")
			or payload.get("senderName")
			or payload.get("senderParticipantId")
			or payload.get("senderUserId")
		)

	def _record_letter_error(self, letter_id: str, exc: Exception) -> None:
		name = frappe.db.get_value(DOCTYPE, {"letter_id": letter_id}, "name")
		if name:
			frappe.db.set_value(DOCTYPE, name, "sync_error", str(exc)[:500], update_modified=False)
			frappe.db.commit()

	def _start_log(self):
		log = frappe.get_doc(
			{"doctype": "ePost Sync Log", "started_at": now_datetime(), "status": "Running"}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		return log

	def _finish(self, log, status: str) -> dict:
		summary = {
			"status": status,
			"letters_seen": self.seen,
			"letters_new": self.created,
			"files_downloaded": self.downloaded,
			"letters_analyzed": self.analyzed,
			"errors": len(self.errors),
		}

		log.update(
			{
				"ended_at": now_datetime(),
				"status": status,
				"letters_seen": self.seen,
				"letters_new": self.created,
				"files_downloaded": self.downloaded,
				"letters_analyzed": self.analyzed,
				"errors": "\n".join(self.errors)[:100000] or None,
			}
		)
		log.save(ignore_permissions=True)

		frappe.db.set_single_value(
			"ePost Settings",
			{
				"last_sync_at": now_datetime(),
				"last_sync_status": (
					f"{status} — {self.seen} seen, {self.created} new, {self.downloaded} downloaded"
				),
			},
		)
		frappe.db.commit()
		return summary


def _clamp_to_columns(values: dict) -> dict:
	"""Cut every varchar-backed value down to the width of its column.

	Frappe raises `CharacterLengthExceededError` rather than truncating, and the
	per-letter guard turns that into no row at all: a letter with a 141-character
	title is not merely missing a title, it is missing from ERPNext entirely. It
	cannot even carry its own `sync_error`, because the row that reason would be
	written to was never created — so the only trace is one line in the Sync Log,
	repeated every hour, forever.

	Nothing is lost by cutting: the payload is stored verbatim in `raw_metadata`
	on the same row.

	The width is read the way Frappe checks it (`BaseDocument._validate_length`):
	the field's own `length` if it has one, otherwise the default for its column
	type. Reading it from the meta rather than hard-coding 140 keeps this correct
	if a field is ever widened.
	"""
	meta = frappe.get_meta(DOCTYPE)
	clamped = {}

	for fieldname, value in values.items():
		limit = _varchar_limit(meta.get_field(fieldname))
		if limit and isinstance(value, str) and len(value) > limit:
			value = value[:limit]
		clamped[fieldname] = value

	return clamped


def _varchar_limit(field: Any) -> int:
	"""The column width for `field`, or 0 when it is not a varchar."""
	if not field:
		return 0

	column_type, default_length = (frappe.db.type_map.get(field.fieldtype) or (None, None))[:2]
	if column_type != "varchar":
		return 0
	return cint(field.get("length")) or cint(default_length)


def _document_types(payload: dict) -> str | None:
	"""The letter's categories, case-folded so one concept is one filter value.

	The live letterbox spells the same category three ways — across 217 letters
	on 2026-09-01, `Invoice` 66, `INVOICE` 30, `invoice` 23 — so filtering the
	stored string offers three buckets for what is one thing, and the field
	exists to be filtered on. Lowercasing merges them.

	Only the case is touched. Nothing is mapped onto a taxonomy this app made up:
	an unrecognised type survives as itself, and `raw_metadata` on the same row
	keeps the payload with its original spelling. The de-duplication is the same
	rule applied twice over — once folded, `["Invoice", "invoice"]` is one value
	said twice, not two categories.
	"""
	seen: dict[str, None] = {}
	for value in payload.get("documentTypes") or []:
		folded = str(value).strip().lower()
		if folded:
			seen.setdefault(folded)
	return ", ".join(seen) or None


def _safe_name(value: Any) -> str:
	"""Reduce a service-supplied string to characters that can only be a name.

	Frappe builds the stored file path from `file_name`, so a value shaped like
	a path would decide where the file lands.
	"""
	cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", str(value or ""))
	return re.sub(r"^\.+", "_", cleaned) or "letter"


def _parse_datetime(value: Any) -> datetime | None:
	"""ePost sends UTC ISO-8601 (`2021-09-29T04:21:10.163Z`); Frappe stores
	naive datetimes in the site timezone."""
	if not value:
		return None

	text = str(value).strip()
	if text.endswith("Z"):
		text = text[:-1] + "+00:00"

	try:
		parsed = datetime.fromisoformat(text)
	except ValueError:
		return None

	if parsed.tzinfo is None:
		return parsed

	utc_naive = parsed.astimezone(UTC).replace(tzinfo=None)
	return convert_utc_to_system_timezone(utc_naive).replace(tzinfo=None)
