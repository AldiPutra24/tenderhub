"""SPSE live scraper v2.

Same CLI and flow as scrape_spse_live, with three speed fixes:

- B1: list rows are written per DataTables page in one transaction. Existing
  tenders for the page are prefetched with a single query, unchanged rows are
  skipped, new rows go through bulk_create and changed rows through
  bulk_update.
- B2: raw_data is stored as real JSON and replaced per key ("spse_list",
  "spse_detail") instead of wrapping the old value in "previous" on every run.
  Legacy nested/repr values are flattened the first time a row is written.
- B3: the detail session is warmed once per slug instead of before every
  detail request.
"""

import ast
import json
import random
import time
from pathlib import Path

from django.db import InterfaceError, OperationalError, close_old_connections, transaction
from django.utils import timezone

from tenders.management.commands import scrape_spse_live as v1
from tenders.management.commands.scrape_spse_live import (
    BASE_URL,
    DB_RETRY_ATTEMPTS,
    append_year_to_sumber_dana,
    clean_html,
    clean_package_name,
    fetch_detail_html,
    is_tender_ulang,
    normalize_status,
    normalize_status_from_tahapan,
    parse_detail_html,
    parse_jenis_pengadaan_tahun,
    parse_money,
    reconnect_db,
    resolve_spse_source,
    run_db_retry,
)
from tenders.models import Tender


CHECKPOINT_PATH = Path(__file__).resolve().parents[3] / "cache" / "scrape_progress_v2.json"
LEGACY_RAW_MAX_CHARS = 4000
MAX_PREVIOUS_DEPTH = 50

LIST_FIELDS = (
    "nama_paket",
    "instansi",
    "klpd_instansi",
    "tahapan",
    "status",
    "tender_ulang",
    "alasan_ulang",
    "nilai_hps",
    "jenis_pengadaan",
    "metode_pengadaan",
    "metode_pemilihan",
    "metode_evaluasi",
    "tahun_anggaran",
    "lpse_slug",
    "lpse_name",
    "lpse_detail_url",
    "nilai_kontrak",
    "detail_url",
    "data_source",
)


# --- raw_data (B2) ----------------------------------------------------------

def _parse_raw_text(value):
    if isinstance(value, dict):
        return value
    text = str(value)
    try:
        return json.loads(text)
    except ValueError:
        pass
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None


def load_raw_data(value, _depth=0):
    """Parse raw_data (JSON, legacy Python repr, or nested "previous") to a flat dict.

    Newer keys win over keys found deeper in the "previous" chain.
    """
    if value in (None, "", {}):
        return {}

    data = _parse_raw_text(value)
    if data is None:
        return {"legacy_raw": str(value)[:LEGACY_RAW_MAX_CHARS]}
    if not isinstance(data, dict):
        return {"legacy_raw": str(data)[:LEGACY_RAW_MAX_CHARS]}

    result = {key: item for key, item in data.items() if key != "previous"}
    previous = data.get("previous")
    if previous and _depth < MAX_PREVIOUS_DEPTH:
        for key, item in load_raw_data(previous, _depth + 1).items():
            result.setdefault(key, item)
    return result


def merge_raw_data(existing, key, value):
    merged = load_raw_data(existing)
    merged[key] = value
    return json.dumps(merged, ensure_ascii=False, default=str)


# --- list rows (B1) ---------------------------------------------------------

def build_list_entry(row, slug, lpse_name):
    """Parse one DataTables row. Returns None for unusable rows."""
    if not isinstance(row, list) or len(row) < 11:
        return None

    kode_tender = clean_html(row[0])
    if not kode_tender:
        return None

    tender_ulang = is_tender_ulang(row[1])
    tahapan = clean_html(row[3])
    jenis_pengadaan, tahun_anggaran = parse_jenis_pengadaan_tahun(row[8])
    detail_url = f"{BASE_URL}/{slug}/lelang/{kode_tender}/pengumumanlelang"
    klpd_instansi = clean_html(row[2])

    values = {
        "nama_paket": clean_package_name(row[1]),
        "instansi": klpd_instansi,
        "klpd_instansi": klpd_instansi,
        "tahapan": tahapan,
        "status": normalize_status(tahapan),
        "nilai_hps": parse_money(row[4]),
        "jenis_pengadaan": jenis_pengadaan,
        "metode_pengadaan": clean_html(row[5]),
        "metode_pemilihan": clean_html(row[6]),
        "metode_evaluasi": clean_html(row[7]),
        "tahun_anggaran": tahun_anggaran,
        "lpse_slug": slug,
        "lpse_name": lpse_name or slug,
        "lpse_detail_url": detail_url,
        "nilai_kontrak": parse_money(row[10]),
    }
    if tender_ulang:
        values["tender_ulang"] = True
        values["alasan_ulang"] = "Terdeteksi badge Tender Ulang pada daftar tender SPSE"

    defaults = {field: value for field, value in values.items() if value not in (None, "")}

    raw_payload = {
        "source": "spse_inaproc_datatables",
        "slug": slug,
        "detail_url": detail_url,
        "tender_ulang": tender_ulang,
        "row": row,
    }
    return {
        "kode_tender": kode_tender,
        "defaults": defaults,
        "detail_url": detail_url,
        "raw_payload": raw_payload,
    }


def index_existing(tenders):
    """Index prefetched tenders the same way find_spse_tender() resolves them."""
    by_exact = {}
    by_blank = {}
    by_code = {}
    for tender in sorted(tenders, key=lambda item: item.pk):
        slug = tender.lpse_slug or ""
        by_exact.setdefault((tender.kode_tender, slug), tender)
        by_code.setdefault(tender.kode_tender, tender)
        if not slug:
            by_blank.setdefault(tender.kode_tender, tender)
    return by_exact, by_blank, by_code


def resolve_existing(kode_tender, slug, by_exact, by_blank, by_code):
    if slug:
        existing = by_exact.get((kode_tender, slug)) or by_blank.get(kode_tender)
        if existing:
            return existing
    return by_code.get(kode_tender)


def write_list_page(entries):
    """Upsert one page of parsed list entries in a single transaction.

    Returns (created_codes, updated_codes, unchanged_count).
    """
    by_kode = {}
    for entry in entries:
        by_kode[entry["kode_tender"]] = entry  # later duplicate in a page wins

    existing = list(Tender.objects.filter(kode_tender__in=list(by_kode)))
    by_exact, by_blank, by_code = index_existing(existing)

    now = timezone.now()
    to_create = []
    to_update = []
    update_fields = set()
    created_codes = []
    updated_codes = []
    unchanged = 0

    for kode_tender, entry in by_kode.items():
        defaults = dict(entry["defaults"])
        tender = resolve_existing(
            kode_tender, defaults.get("lpse_slug", ""), by_exact, by_blank, by_code
        )
        defaults["data_source"] = resolve_spse_source(tender)
        if not tender or not tender.detail_url:
            defaults["detail_url"] = entry["detail_url"]

        if tender is None:
            to_create.append(
                Tender(
                    kode_tender=kode_tender,
                    raw_data=merge_raw_data(None, "spse_list", entry["raw_payload"]),
                    **defaults,
                )
            )
            created_codes.append(kode_tender)
            continue

        changed = [field for field, value in defaults.items() if getattr(tender, field) != value]
        if not changed:
            unchanged += 1
            continue

        for field in changed:
            setattr(tender, field, defaults[field])
        tender.raw_data = merge_raw_data(tender.raw_data, "spse_list", entry["raw_payload"])
        tender.updated_at = now
        update_fields.update(changed)
        to_update.append(tender)
        updated_codes.append(kode_tender)

    with transaction.atomic():
        if to_create:
            Tender.objects.bulk_create(to_create)
        if to_update:
            Tender.objects.bulk_update(
                to_update,
                sorted(update_fields | {"raw_data", "updated_at"}),
            )

    return created_codes, updated_codes, unchanged


# --- detail ------------------------------------------------------------------

def apply_detail_to_tender_v2(tender, parsed):
    """Save only fields that changed. Returns True when a write happened."""
    values = {
        "nama_paket": parsed.get("nama_paket"),
        "tanggal_pembuatan": parsed.get("tanggal_pembuatan"),
        "tahapan": parsed.get("tahapan"),
        "status": parsed.get("status"),
        "tender_ulang": parsed.get("tender_ulang"),
        "alasan_ulang": parsed.get("alasan_ulang"),
        "klpd_instansi": parsed.get("klpd_instansi"),
        "instansi": parsed.get("instansi"),
        "satuankerja": parsed.get("satuankerja"),
        "jenis_pengadaan": parsed.get("jenis_pengadaan"),
        "metode_pengadaan": parsed.get("metode_pengadaan"),
        "metode_kualifikasi": parsed.get("metode_kualifikasi"),
        "metode_pemilihan": parsed.get("metode_pemilihan"),
        "tahun_anggaran": parsed.get("tahun_anggaran"),
        "nilai_pagu": parsed.get("nilai_pagu"),
        "nilai_hps": parsed.get("nilai_hps"),
        "jenis_kontrak": parsed.get("jenis_kontrak"),
        "lokasi_pekerjaan": parsed.get("lokasi_pekerjaan"),
        "peserta_count": parsed.get("peserta_count"),
        "kode_rup": parsed.get("kode_rup"),
        "nama_paket_rup": parsed.get("nama_paket_rup"),
        "sumber_dana": append_year_to_sumber_dana(parsed.get("sumber_dana"), parsed.get("tahun_anggaran")),
        "uraian_pekerjaan": parsed.get("uraian_pekerjaan"),
        "uraian_pekerjaan_nama_file": parsed.get("uraian_pekerjaan_nama_file"),
        "dokumen": parsed.get("dokumen"),
        "data_source": resolve_spse_source(tender),
        "lpse_detail_url": parsed.get("detail_url"),
    }
    if not tender.detail_url:
        values["detail_url"] = parsed.get("detail_url")

    changed = [
        field
        for field, value in values.items()
        if value not in (None, "") and getattr(tender, field) != value
    ]
    if not changed:
        return False

    for field in changed:
        setattr(tender, field, values[field])

    detail_payload = {
        key: value.isoformat() if hasattr(value, "isoformat") else value
        for key, value in parsed.items()
        if key != "labels"
    }
    detail_payload["labels"] = parsed.get("labels", {})
    tender.raw_data = merge_raw_data(tender.raw_data, "spse_detail", detail_payload)
    tender.save(update_fields=changed + ["raw_data", "updated_at"])
    return True


class Command(v1.Command):
    help = (
        "Scrape live SPSE INAPROC tenders (v2: page-batched DB writes, "
        "JSON raw_data, one session warm-up per slug)"
    )

    # Separate checkpoint so v1 and v2 runs never resume each other's state.

    def save_checkpoint(self, payload):
        CHECKPOINT_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = CHECKPOINT_PATH.with_name(CHECKPOINT_PATH.name + ".tmp")
        try:
            with tmp_path.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            tmp_path.replace(CHECKPOINT_PATH)
        except OSError as exc:
            self.stderr.write(self.style.WARNING(f"Checkpoint save failed: {exc}"))

    def load_checkpoint(self):
        try:
            with CHECKPOINT_PATH.open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError, TypeError):
            return None

    def clear_checkpoint(self):
        try:
            CHECKPOINT_PATH.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            self.stderr.write(self.style.WARNING(f"Could not remove checkpoint: {exc}"))
        self._checkpoint_state = None

    def handle(self, *args, **options):
        self._warmed_slugs = set()
        return super().handle(*args, **options)

    # --- list phase (B1) -----------------------------------------------------

    def scrape_slug(
        self,
        slug,
        lpse_name,
        tahun,
        max_pages,
        length,
        sleep_min,
        sleep_max,
        enrich_detail=False,
        limit_details=None,
        detail_statuses=None,
        list_statuses=None,
        missing_detail_only=False,
    ):
        self.stdout.write(f"START slug={slug} tahun={tahun}")
        list_url = self.build_list_url(slug, tahun)
        try:
            token = self.fetch_authenticity_token(list_url, slug=slug)
        except Exception as exc:
            self.stderr.write(self.style.WARNING(f"Failed slug={slug}: {exc}"))
            return 0, 0, 0, 1

        # The list GET above already established the SPSE session for this slug.
        self._warmed_slugs.add(slug)

        created = updated = skipped = failed = 0
        detail_count = 0
        previous_first_code = None
        seen_page_codes = set()
        page = 1
        start = 0

        while True:
            if max_pages and page > max_pages:
                break

            self.stdout.write(f"Fetching slug={slug} tahun={tahun} page={page} start={start}")
            try:
                payload = self.fetch_datatables_page(slug, tahun, list_url, token, page, start, length)
            except Exception as exc:
                failed += 1
                self.stderr.write(self.style.WARNING(f"Failed slug={slug} page={page}: {exc}"))
                break

            rows = payload.get("data") if isinstance(payload, dict) else None
            if not rows:
                break

            page_codes = self.extract_page_codes(rows)
            first_code = page_codes[0] if page_codes else ""
            if first_code and first_code == previous_first_code:
                self.stderr.write(self.style.WARNING(f"Repeated consecutive first tender code detected: {first_code}"))
                break
            if page_codes in seen_page_codes:
                self.stderr.write(self.style.WARNING("Repeated page tender code tuple detected"))
                break
            previous_first_code = first_code
            seen_page_codes.add(page_codes)

            entries = []
            row_statuses = {}
            page_skipped = 0
            for row in rows:
                row_status = normalize_status_from_tahapan(row[3] if isinstance(row, list) and len(row) > 3 else "")
                if not self.status_matches(row_status, list_statuses):
                    page_skipped += 1
                    continue
                entry = build_list_entry(row, slug, lpse_name)
                if entry is None:
                    page_skipped += 1
                    continue
                entries.append(entry)
                row_statuses[entry["kode_tender"]] = row_status

            close_old_connections()
            page_created = page_updated = page_unchanged = page_failed = 0
            changed_codes = []
            if entries:
                try:
                    created_codes, updated_codes, page_unchanged = run_db_retry(write_list_page, entries)
                    page_created = len(created_codes)
                    page_updated = len(updated_codes)
                    changed_codes = created_codes + updated_codes
                except (InterfaceError, OperationalError) as exc:
                    reconnect_db()
                    page_failed = len(entries)
                    self.stderr.write(
                        self.style.WARNING(f"Database page failed after {DB_RETRY_ATTEMPTS} retries: {exc}")
                    )
                except Exception as exc:
                    page_failed = len(entries)
                    self.stderr.write(self.style.WARNING(f"Page write failed: {exc}"))

            if enrich_detail:
                for kode_tender in changed_codes:
                    if not self.status_matches(row_statuses.get(kode_tender, ""), detail_statuses):
                        continue
                    if limit_details is not None and detail_count >= limit_details:
                        break
                    try:
                        detail_result = run_db_retry(
                            self.enrich_tender_by_kode,
                            kode_tender,
                            slug,
                            sleep_min,
                            sleep_max,
                            detail_statuses,
                            missing_detail_only,
                        )
                    except Exception as exc:
                        reconnect_db()
                        detail_result = "failed"
                        self.stderr.write(self.style.WARNING(f"Detail failed kode_tender={kode_tender}: {exc}"))
                    detail_count += 1
                    if detail_result == "failed":
                        page_failed += 1
                    elif detail_result == "skipped":
                        page_skipped += 1

            created += page_created
            updated += page_updated
            skipped += page_skipped + page_unchanged
            failed += page_failed

            self.stdout.write(
                f"PAGE slug={slug} start={start} count={len(rows)} "
                f"created={page_created} updated={page_updated} unchanged={page_unchanged} "
                f"skipped={page_skipped} failed={page_failed}"
            )
            page += 1
            start += length
            time.sleep(random.uniform(sleep_min, sleep_max))

        self.stdout.write(
            f"DONE slug={slug} pages={page - 1} created={created} "
            f"updated={updated} skipped={skipped} failed={failed}"
        )
        return created, updated, skipped, failed

    # --- detail phase (B2 writes, B3 warm-up) --------------------------------

    def warm_detail_session(self, slug):
        if slug in self._warmed_slugs:
            return
        super().warm_detail_session(slug)
        self._warmed_slugs.add(slug)

    def enrich_tender_detail(self, tender, slug, sleep_min, sleep_max):
        detail_url = tender.detail_url or tender.lpse_detail_url
        if not detail_url:
            if not slug:
                self.stderr.write(self.style.WARNING(f"Detail skipped kode_tender={tender.kode_tender}: missing slug/detail_url"))
                return "skipped"
            detail_url = v1.build_detail_url(slug, tender.kode_tender)

        slug = slug or self.extract_slug_from_detail_url(detail_url)
        if slug:
            self.warm_detail_session(slug)

        self.stdout.write(f"DETAIL kode_tender={tender.kode_tender} url={detail_url}")
        try:
            html = fetch_detail_html(self.session, detail_url)
            parsed = parse_detail_html(html, detail_url)
            run_db_retry(apply_detail_to_tender_v2, tender, parsed)
        except (InterfaceError, OperationalError) as exc:
            reconnect_db()
            self.stderr.write(self.style.WARNING(f"Detail failed kode_tender={tender.kode_tender}: DB error: {exc}"))
            return "failed"
        except Exception as exc:
            self.stderr.write(self.style.WARNING(f"Detail failed kode_tender={tender.kode_tender}: {exc}"))
            return "failed"

        time.sleep(random.uniform(max(0.5, sleep_min), max(1.5, sleep_max)))
        return "updated"
