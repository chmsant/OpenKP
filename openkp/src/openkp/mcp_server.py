"""OpenKP MCP server.

Exposes Kaiser Permanente patient-portal actions as MCP tools so Claude can
read and (eventually) write to your medical record.

Run directly:
    python -m openkp.mcp_server

Or via the installed script:
    openkp

Connect from Claude Desktop by adding this to your MCP config:

    {
      "mcpServers": {
        "openkp": {
          "command": "/path/to/venv/bin/openkp"
        }
      }
    }

The full tool inventory lives in `openkp/README.md`. See `DESIGN.md` for the
write-tool preview/commit pattern and audit-log contract.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, TypeVar

from mcp.server.fastmcp import FastMCP

from openkp import __version__
from openkp.config import Config, load_config
from openkp.scrapers.access_logs import fetch_access_log
from openkp.scrapers.allergies import fetch_allergies
from openkp.scrapers.appointments import fetch_appointments, fetch_past_visits
from openkp.scrapers.care_team import fetch_care_team
from openkp.scrapers.immunizations import fetch_immunizations
from openkp.scrapers.implants import fetch_implants
from openkp.scrapers.visit_notes import (
    download_visit_avs_pdf as _download_visit_avs_pdf,
    fetch_visit_notes,
)
from openkp.scrapers.labs import (
    download_lab_result_pdf as _download_lab_result_pdf,
    fetch_lab_result,
    fetch_lab_results,
)
from openkp.scrapers.chart_medications import fetch_chart_medications
from openkp.scrapers.medications import fetch_medications
from openkp.scrapers.messages import (
    download_message_attachment as _download_message_attachment,
    fetch_message,
    fetch_messages,
    list_message_recipients as _list_message_recipients,
    list_message_topics as _list_message_topics,
    send_message as _send_message,
)
from openkp.scrapers.problems import fetch_problems
from openkp.scrapers.proxy import (
    ProxyContextError,
    ProxySelector,
    assert_still_active,
    ensure_context,
    fetch_proxy_subjects,
)
from openkp.scrapers.profile import fetch_profile
from openkp.scrapers.refill import (
    fetch_refill_order,
    request_refill as _request_refill,
)
from openkp.scrapers.request import KaiserRequest
from openkp.scrapers.session import SessionStore
from openkp.scrapers.upcoming_orders import (
    fetch_upcoming_order_instructions,
    fetch_upcoming_orders,
)

logger = logging.getLogger("openkp")

mcp = FastMCP("OpenKP")

_session_store: SessionStore | None = None


# --- proxy (act-for) mode ---------------------------------------------------
#
# A profile with OPENKP_ACT_FOR_ID_SHA256 or OPENKP_ACT_FOR_NAME reads a
# dependent's chart through the account holder's login. Not every Kaiser
# surface follows the switch (profile and pharmacy stay on the account
# holder), so proxy mode is deny-by-default: `_get_session_store` refuses
# unless the calling tool opted in with `_proxy_read` (switch, verify, run,
# re-verify) or `_allow_in_proxy` (no chart data involved). Write tools
# never opt in.

T = TypeVar("T")

_proxy_allowed: ContextVar[bool] = ContextVar("openkp_proxy_allowed", default=False)
PROXY_MARKER_FILE = "proxy-profile"

PROXY_REFUSAL = (
    "This OpenKP profile reads a dependent's chart (OPENKP_ACT_FOR_*). This tool "
    "isn't verified to follow Kaiser's proxy switch, so it's disabled here to avoid "
    "returning the account holder's data under the dependent's name. Use the "
    "account holder's own profile for it."
)


def _selector(cfg: Config) -> ProxySelector:
    return ProxySelector(id_sha256=cfg.act_for_id_sha256, display_name=cfg.act_for_name)


def _check_proxy_marker(cfg: Config) -> None:
    """Keep proxy and normal profiles from sharing a data dir (and a session)."""
    marker = cfg.data_dir / PROXY_MARKER_FILE
    if cfg.is_proxy:
        if not marker.exists():
            marker.write_text("This data dir belongs to an OpenKP proxy (act-for) profile.\n")
    elif marker.exists():
        raise RuntimeError(
            f"{cfg.data_dir} belongs to a proxy (act-for) profile, but this server isn't "
            "configured as one. Give each profile its own OPENKP_DATA_DIR."
        )


@contextmanager
def _allow_in_proxy() -> Iterator[None]:
    token = _proxy_allowed.set(True)
    try:
        yield
    finally:
        _proxy_allowed.reset(token)


async def _proxy_read(fn: Callable[[KaiserRequest], Awaitable[T]]) -> T:
    """Run a read that is verified to follow the proxy switch.

    Normal profile: just runs it. Proxy profile: puts the session on the
    configured dependent's chart and verifies that, runs the read, then
    discards the result if the session re-authenticated mid-call (a re-login
    resets the chart to the account holder) or the active chart changed.
    """
    cfg = load_config()
    with _allow_in_proxy():
        store = _get_session_store()
        client = KaiserRequest(store, carry_cookies=cfg.is_proxy)
        if not cfg.is_proxy:
            return await fn(client)
        target = await ensure_context(client, _selector(cfg))
        generation = store.generation
        result = await fn(client)
        if store.generation != generation:
            raise ProxyContextError(
                "Kaiser signed in again during the call, which resets the active chart. "
                "The result was discarded. Try again."
            )
        await assert_still_active(client, target)
        return result


async def _proxy_download(fn: Callable[[KaiserRequest], Awaitable[T]]) -> T:
    """`_proxy_read` for tools that save a file.

    If the after-read chart check fails, the file the tool just saved is
    removed, so a download that can't be attributed to the right chart
    doesn't stay on disk. Outcomes are expected to carry `status` and `path`.
    """
    saved: list[Any] = []

    async def run(client: KaiserRequest) -> T:
        outcome = await fn(client)
        saved.append(outcome)
        return outcome

    try:
        return await _proxy_read(run)
    except ProxyContextError:
        for o in saved:
            path = getattr(o, "path", None)
            if getattr(o, "status", None) == "downloaded" and path:
                Path(path).unlink(missing_ok=True)
        raise


def _get_session_store() -> SessionStore:
    """Lazy singleton. Built on first authenticated tool call, reused thereafter.

    In a proxy profile this refuses unless the calling tool opted in.
    """
    global _session_store
    cfg = load_config()
    if cfg.is_proxy and not _proxy_allowed.get():
        raise RuntimeError(PROXY_REFUSAL)
    _check_proxy_marker(cfg)
    if _session_store is None:
        _session_store = SessionStore(cfg.data_dir, cfg.username, cfg.password)
    return _session_store


def _downloads_dir(store: SessionStore) -> Path:
    """Downloads live under this process's data dir, so profiles stay separate."""
    return store.data_dir / "downloads"


@mcp.tool()
def ping() -> str:
    """Smoke test. Returns 'pong' if the MCP server is alive."""
    return "pong"


@mcp.tool()
def whoami() -> dict:
    """Return the configured Kaiser username and data directory. Does NOT return the password."""
    cfg = load_config()
    return {
        "username": cfg.username,
        "data_dir": str(cfg.data_dir),
        "profile": cfg.profile,
        "login_mode": "interactive" if cfg.interactive_login else "stored",
        "acting_for": _selector(cfg).describe() if cfg.is_proxy else None,
        "version": __version__,
    }


@mcp.tool()
async def list_proxy_targets() -> dict:
    """List the charts this login can act for, with id fingerprints.

    Use it once to set up a proxy profile for a dependent: copy the
    dependent's `id_sha256` into that profile's OPENKP_ACT_FOR_ID_SHA256.
    The fingerprint stays valid when Kaiser renames the chart (newborn charts
    start with a placeholder name). Raw ids are never returned.

    Read-only. It doesn't switch the active chart.
    """
    cfg = load_config()
    with _allow_in_proxy():
        client = KaiserRequest(_get_session_store())
        subjects = await fetch_proxy_subjects(client)
    sel = _selector(cfg)
    return {
        "proxy_profile": cfg.is_proxy,
        "targets": [
            {
                "display_name": s.display_name,
                "is_self": s.is_self,
                "is_selected": s.is_selected,
                "id_sha256": s.fingerprint,
                "configured_target": cfg.is_proxy and (
                    (bool(sel.id_sha256) and s.fingerprint.startswith(sel.id_sha256))
                    or (not sel.id_sha256 and s.display_name.casefold() == sel.display_name.casefold())
                ),
            }
            for s in subjects
        ],
    }


@mcp.tool()
async def session_check() -> dict:
    """Verify end-to-end auth: can we reach an authenticated Kaiser endpoint?

    Triggers the full auth path on first call: silent session refresh if the
    persistent profile is still good, otherwise a visible Chromium window for
    interactive login (including any MFA). Subsequent calls are silent.

    Returns a summary of the probe, never PHI. Use `get_profile` (when it
    lands) for actual user data.
    """
    with _allow_in_proxy():  # a keepalive probe carries no chart data
        store = _get_session_store()
    client = KaiserRequest(store)

    probe_path = "/mychartcn/keepalive.asp?cnt=1"
    probe_headers = {
        "Accept": "*/*",
        "Referer": "https://healthy.kaiserpermanente.org/mychartcn/Home?lang=en-US",
        "X-Requested-With": "XMLHttpRequest",
    }

    try:
        response = await client.get(probe_path, headers=probe_headers)
    except Exception as exc:
        logger.exception("session_check failed")
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    session = await store.get_session()
    return {
        "status": "alive" if response.status_code == 200 else "unexpected",
        "probe_url": probe_path,
        "probe_status": response.status_code,
        "cookie_count": len(session.cookies),
    }


@mcp.tool()
async def get_profile() -> dict:
    """Return the patient's profile: demographics, contact info, insurance plans.

    Source: Kaiser's `/mycare/v1.0/user` endpoint, called with the pharmacy
    consumer identity. See ADR-006 for why.

    Returns a dict shaped like the `Profile` pydantic model in
    `openkp.scrapers.profile`, including PCP (from `CareTeam/Load`) and
    `emergency_contacts` (from `Demographics/Relationships/GetRelationshipList`,
    which also covers DPOAHC healthcare agents). Either nested fetch failing
    leaves its slot null / empty rather than failing the whole call.

    See `docs/research/endpoints/profile.md` and `emergency_contacts.md`.
    """
    store = _get_session_store()
    client = KaiserRequest(store)
    profile = await fetch_profile(client)
    return profile.model_dump()


@mcp.tool()
async def list_messages(
    folder: str = "inbox",
    search: str | None = None,
    before_iso: str | None = None,
    limit: int = 50,
    deep_search: bool = False,
    max_pages: int = 30,
) -> list[dict]:
    """List message threads from the Kaiser message center.

    Args:
      folder: Which folder to list. One of "inbox", "archive", "bookmarked",
        "automated", "appointments". Defaults to "inbox".
      search: Optional search string. Kaiser matches against subject, body,
        and sender.
      before_iso: Pagination cursor. Pass the ISO timestamp of the oldest
        thread from a previous page to fetch older results.
      limit: Max threads to return in single-page mode. Clamped to 50
        (Kaiser's per-page max). Ignored when `deep_search=True`.
      deep_search: If True, walk pagination across the full inbox history.
        Use this when searching for older threads — Kaiser's `searchQuery`
        only matches within one loaded page (≈50 threads), so a default
        search misses anything older. Costs one round trip per page until
        Kaiser reports no more results or `max_pages` is hit.
      max_pages: Hard cap on pages walked in deep-search mode. Default 30
        (≈1500 threads worth of history, sufficient for most accounts).

    Returns a list of thread summaries, each shaped like the `MessageThread`
    pydantic model in `openkp.scrapers.messages`. The `id` field is the
    thread handle you pass to `read_message`.

    See `docs/research/endpoints/messages.md`.
    """
    threads = await _proxy_read(
        lambda client: fetch_messages(
            client,
            folder=folder,
            search=search,
            before_iso=before_iso,
            limit=limit,
            deep_search=deep_search,
            max_pages=max_pages,
        )
    )
    return [t.model_dump() for t in threads]


@mcp.tool()
async def read_message(thread_id: str) -> dict | None:
    """Read a single message thread in full, including every message's body.

    Args:
      thread_id: The `id` field from a `list_messages` result.

    Returns a dict shaped like the `MessageThreadDetail` pydantic model. The
    `messages` array is ordered most-recent-first per Kaiser's convention.
    Message bodies are HTML-stripped to plain text. Each message's
    `attachments[]` carries `dcs_id`, `name`, and `file_extension` — pass
    `dcs_id` to `download_message_attachment` to fetch the binary. Returns
    `None` if the thread cannot be found.

    See `docs/research/endpoints/messages.md`.
    """
    thread = await _proxy_read(lambda client: fetch_message(client, thread_id))
    return thread.model_dump() if thread else None


@mcp.tool()
async def download_message_attachment(
    dcs_id: str,
    file_extension: str = "PDF",
    display_name: str | None = None,
    organization_id: str = "",
) -> dict:
    """Download a message attachment to disk and return its local path.

    Args:
      dcs_id: The `dcs_id` field from a `read_message` attachment.
      file_extension: Kaiser's extension marker (e.g. "PDF", "JPG"). Pass
        through from the attachment metadata.
      display_name: Optional override for the saved filename. If omitted,
        Kaiser's display name is used.
      organization_id: Cross-region attachment marker. Empty string is the
        common same-region case.

    Saved under `<data dir>/downloads/` (default `~/.openkp/downloads/`, same directory as lab PDFs). Returns
    a dict shaped like `MessageAttachmentDownload`, with `status` being:
      - "downloaded" — saved, `path` holds the local filesystem path.
      - "error"      — `reason` holds a short explanation.

    The bytes are NOT returned through MCP — too big for Claude's context.
    Hand the path to a separate PDF / image reading tool, or open locally.
    """
    outcome = await _proxy_download(
        lambda client: _download_message_attachment(
            client,
            dcs_id=dcs_id,
            file_extension=file_extension,
            display_name=display_name,
            organization_id=organization_id,
            download_dir=_downloads_dir(client.session_store),
        )
    )
    return outcome.model_dump()


@mcp.tool()
async def list_lab_results(
    search: str = "",
    limit: int = 50,
    include_all_types: bool = False,
) -> list[dict]:
    """List recent lab result orders (newest first, LAB type by default).

    Args:
      search: Optional search string. Kaiser matches against order names and
        (empirically) other fields. Empty = no filter.
      limit: Max orders to return. Clamped to 200 (Kaiser's ceiling).
      include_all_types: If False (default), only LAB-type results. If True,
        also include IMAGING (radiology, ECG, cardiac device checks) and
        OTHER (pathology, transcriptions).

    Returns a list of summaries shaped like the `LabResult` pydantic model in
    `openkp.scrapers.labs`. The `order_key` is the handle you pass to
    `read_lab_result` or `download_lab_result_pdf` for a specific result.

    See `docs/research/endpoints/labs.md`.
    """
    results = await _proxy_read(
        lambda client: fetch_lab_results(
            client,
            search=search,
            limit=limit,
            include_all_types=include_all_types,
        )
    )
    return [r.model_dump() for r in results]


@mcp.tool()
async def read_lab_result(order_key: str) -> dict | None:
    """Read one result in full: components, values, reference ranges, narrative.

    Args:
      order_key: The `order_key` field from a `list_lab_results` result.

    For LAB-type results, the `components` array carries each individual
    measurement with `value`, `numeric_value`, `units`, `reference_range`, and
    `is_abnormal`. For IMAGING / OTHER results, the `narrative`, `impression`,
    and `result_note` fields carry the prose text (HTML-stripped).

    `has_pdf` tells you whether `download_lab_result_pdf` will return a file.
    Returns `None` if the order cannot be found.
    """
    result = await _proxy_read(lambda client: fetch_lab_result(client, order_key))
    return result.model_dump() if result else None


@mcp.tool()
async def download_lab_result_pdf(order_key: str) -> dict:
    """Download the kp.org-generated PDF report for one result, save to disk.

    Args:
      order_key: The `order_key` field from a `list_lab_results` result.

    The PDF is saved under `<data dir>/downloads/` (default `~/.openkp/downloads/`). Returns a dict shaped like
    the `LabPdfDownload` pydantic model, with `status` being one of:
      - "downloaded" — PDF saved, `path` holds the local filesystem path.
      - "generation_in_progress" — Kaiser is building the PDF on demand. Wait
        ~30 seconds and call this tool again with the same order_key.
      - "no_pdf_available" — Kaiser does not have a PDF for this order (typical
        for simple LAB results). Don't retry, the doc will not appear.
      - "error" — Something went wrong, `reason` holds a short explanation.

    For large PDFs (cardiac device interrogation reports, imaging studies),
    the path is what you'd hand to a separate PDF-reading tool or open locally.
    The bytes are NOT returned through MCP — too big for Claude's context.
    """
    outcome = await _proxy_download(
        lambda client: _download_lab_result_pdf(
            client, order_key, download_dir=_downloads_dir(client.session_store)
        )
    )
    return outcome.model_dump()


@mcp.tool()
async def list_medications(filter: str = "all") -> dict:
    """List active and recent prescriptions (medication list).

    Args:
      filter: "all" (default) returns the full medication list — both
        currently-orderable and not. "fillable" narrows to Rx that Kaiser
        flags as currently refillable per its own timing / inventory /
        regulatory rules.

    Returns a dict shaped like the `MedicationsResponse` pydantic model in
    `openkp.scrapers.medications`, with a `medications` array plus summary
    counts (`total_count`, `refillable_count`, `recent_refillable_count`)
    and the upstream `status_code` / `status_details`.

    Each medication carries: name + brand_name, sig (`instructions`),
    `prescriber`, `rx_number`, `days_supply`, `refills_remaining`, `copay`,
    `last_refill_date`, `next_fill_date`, `next_fill_eligible_date`, NDC,
    plus boolean state for mailable / first fill / new prescription /
    auto-refill on / eligible / PRN / compound. `is_currently_orderable`
    indicates whether a refill can be placed right now;
    `refill_blocked_reason` carries Kaiser's reason code when blocked.

    Source: Kaiser's pharmacy BFF microservices on
    `apims.kaiserpermanente.org`. This is the first OpenKP tool to use the
    BFF — see `docs/research/endpoints/medications.md`.

    Not available in proxy (act-for) profiles: the pharmacy service ignores
    Kaiser's proxy switch. Use `list_chart_medications` there.
    """
    if load_config().is_proxy:
        raise RuntimeError(
            "list_medications reads Kaiser's pharmacy service, which always returns the "
            "signed-in account's prescriptions, not the dependent's. Use "
            "list_chart_medications in this profile."
        )
    store = _get_session_store()
    client = KaiserRequest(store)
    response = await fetch_medications(client, filter=filter)
    return response.model_dump()


@mcp.tool()
async def list_chart_medications() -> dict:
    """List the medications on the chart, as MyChart's Medications page shows them.

    Source: `/mychartcn/Clinical/Medications/LoadMedicationsPageData`. Unlike
    `list_medications` (the pharmacy service), this follows Kaiser's proxy
    switch, so it works in proxy (act-for) profiles too.

    Returns a dict shaped like `ChartMedicationsResponse` in
    `openkp.scrapers.chart_medications`: `medications` (each with `name`,
    `friendly_name`, `sig`, `start_date` and `start_date_iso`, `date_kind`
    "prescribed" or "documented", `prescription_number`, ordering and
    authorizing provider names, `organization`, patient- or clinic-reported
    flags, and refill state: `is_refillable`, `refills_remaining`,
    `refill_expiration_date`, `day_supply`, `dispense_quantity`),
    `total_count`, `is_proxy_view`, and `patient_admitted`.

    Dates are Kaiser's display strings with a best-effort ISO date beside
    each. Medicines given during a hospital stay aren't in this list.

    Use `list_medications` (own profile) for pharmacy order status and
    refill eligibility.
    """
    response = await _proxy_read(fetch_chart_medications)
    return response.model_dump()


@mcp.tool()
async def list_problems() -> dict:
    """List active health issues from the patient's problem list.

    The "problem list" is what KP shows on the Health Summary page and the
    dedicated Health Issues page — active diagnoses and ongoing health
    conditions, name + date noted. Useful as the anchor for "what's going
    on with my X" questions and for pairing with the medication list.

    Returns a dict shaped like the `ProblemsResponse` pydantic model in
    `openkp.scrapers.problems`, with a `problems` array plus `total_count`.

    Each problem carries: `id`, `name`, `date_noted` (display string,
    typically `"M/D/YYYY"`), `action_code` (raw int — `0` is the only value
    observed and indicates active), `is_read_only`, and `comments` (clinician
    free text, often null).

    No ICD codes, severity, or resolved-date in this surface — KP does not
    expose those to the patient view. See `docs/research/endpoints/problems.md`.
    """
    store = _get_session_store()
    client = KaiserRequest(store)
    response = await fetch_problems(client)
    return response.model_dump()


@mcp.tool()
async def list_immunizations() -> dict:
    """List vaccines recorded on the chart, grouped by source organization.

    Returns a dict shaped like `ImmunizationsResponse` in
    `openkp.scrapers.immunizations`: `immunizations` (each with `id`, `name`,
    `administered_dates` as Kaiser's display strings, `administered_dates_iso`
    as a best-effort parse that may be null, `organization_name`),
    `organizations` (with per-org `count` and `as_of`), and `total_count`.

    An empty list is valid. Kaiser reports state as-is, no guideline math.
    See `docs/research/endpoints/immunizations.md`.

    Works in proxy (act-for) profiles: the endpoint was confirmed live to
    follow Kaiser's proxy switch.
    """
    response = await _proxy_read(fetch_immunizations)
    return response.model_dump()


@mcp.tool()
async def list_allergies() -> dict:
    """List recorded drug, food, and environmental allergies.

    The most common state is "no known allergies" — empty `allergies` list
    plus `status: "no_known_allergies"`. That is a real, valid medical state,
    not an error.

    Returns a dict shaped like the `AllergiesResponse` pydantic model in
    `openkp.scrapers.allergies`, with `allergies`, `total_count`, `status`
    (one of `"no_known_allergies"`, `"recorded"`, or null when the status
    code is unrecognized), and `status_code` (the raw `AllergiesStatus` int
    from Kaiser).

    Each allergy carries: `id`, `name`, `date_noted`, `action_code`,
    `is_read_only`, `comments`, `reactions` (list of strings), `severity`.

    Per-item field names are inferred from the structurally-identical
    problems endpoint and Epic conventions — no populated allergy has been
    observed live yet. See `docs/research/endpoints/allergies.md`.
    """
    store = _get_session_store()
    client = KaiserRequest(store)
    response = await fetch_allergies(client)
    return response.model_dump()


@mcp.tool()
async def list_care_team() -> dict:
    """List the patient's care team and recent providers.

    This is the "Care Team and Recent Providers" panel from the MyChart home
    page: the primary care provider, specialists, and recently-seen clinicians.
    Use it to answer "who is my doctor / cardiologist / care team", or as the
    lookup step before messaging or scheduling with a specific provider.

    Returns a dict shaped like the `CareTeamResponse` pydantic model in
    `openkp.scrapers.care_team`, with a `providers` array plus `total_count`.

    Each provider carries: `id`, `name`, `specialty` (e.g. "Family Practice",
    "Cardiology"), `relation` (e.g. "Primary Care Provider", "Cardiologist"),
    `department_id`, `is_external` (true for non-KP providers), `photo_url`,
    `provider_page_url` (public bio), `care_team_status` (raw int enum), and
    capability flags `can_message`, `can_schedule`, `can_request_appointment`,
    `can_view_details`.

    IMPORTANT: these flags describe the buttons KP shows on the care team panel
    itself, NOT what OpenKP's other tools can do. `can_message=False` does NOT
    mean the provider is unreachable — messaging runs through a separate surface
    (`list_message_recipients` + `send_message`), where a provider flagged
    `can_message=False` here may still be a valid message recipient. Treat these
    flags as hints about KP's portal UI, not as gates on OpenKP's messaging or
    scheduling tools. To message a provider, check `list_message_recipients`.

    Richer than `get_profile`, which surfaces only the PCP. See
    `docs/research/endpoints/care_team.md`.
    """
    store = _get_session_store()
    client = KaiserRequest(store)
    response = await fetch_care_team(client)
    return response.model_dump()


@mcp.tool()
async def list_implants() -> dict:
    """List the patient's implanted (and explanted) medical devices.

    This is the MyChart "Implants" / device list: pacemakers, ICDs and leads,
    stents, intraocular lenses, orthopedic hardware, and similar. Useful for
    MRI-safety questions, device recall lookups, sharing exact device specs
    with a non-KP provider, or answering "what's implanted in me and when".

    Returns a dict shaped like the `ImplantsResponse` pydantic model in
    `openkp.scrapers.implants`, with an `implants` array plus `total_count`.

    Each implant carries: `id`, `name`, `type` (e.g. "Pacemaker",
    "Cardiac Implant", "Ophthalmology"), `area` (body area, e.g. "Chest",
    "Eye"; null when unknown), `laterality` ("Left"/"Right"), `status`
    (e.g. "Implanted"), `is_explant`, `is_external`, `manufacturer`, `model`,
    `serial`, `udi` (full barcode string), `sdi` (the device-identifier portion
    of the UDI), `lot`, `comments`, `description`, and two procedure blocks:
    `implanted` and `explanted`. Each procedure block (when present) carries
    `date` (display string), `date_iso` ("YYYY-MM-DD", null if unparseable),
    `provider`, `facility`, and `device_count`.

    See `docs/research/endpoints/implants.md`.
    """
    store = _get_session_store()
    client = KaiserRequest(store)
    response = await fetch_implants(client)
    return response.model_dump()


@mcp.tool()
async def list_access_log(kind: str = "third_party", max_pages: int = 5) -> dict:
    """List Kaiser access-log entries.

    Args:
      kind: `"third_party"` for connected apps / outside data access, or
        `"portal"` for the patient's own portal access history. Defaults to
        `"third_party"` because it is the more useful patient-owned-data view.
      max_pages: How many 50-entry pages to walk. Default 5. Hard-capped at 20.

    Returns a dict shaped like the `AccessLogResponse` pydantic model in
    `openkp.scrapers.access_logs`:

      - `entries`: newest-first access-log entries.
      - `total_count`: len(entries).
      - `pages_walked`: pages actually fetched.
      - `has_more`: True if Kaiser likely has more entries beyond this call.
      - `next_cursor`: Kaiser's next `startingLine` cursor when available.
      - `stop_reason`: why the walker stopped.
      - `warnings`: non-empty when Kaiser pagination looked incomplete.

    Third-party entries carry `accessor`, `access_time`, `action`, and
    `access_method`. Portal entries carry `accessor`, `access_time`,
    `entry_type`, and `ccd_action`. OpenKP does not infer whether access was
    appropriate; it only surfaces what Kaiser reports.

    See `docs/research/endpoints/access_logs.md`.
    """
    store = _get_session_store()
    client = KaiserRequest(store)
    response = await fetch_access_log(client, kind=kind, max_pages=max_pages)
    return response.model_dump()


@mcp.tool()
async def list_upcoming_orders() -> dict:
    """List pending tests/procedures that Kaiser says still need action.

    Source: Kaiser's Upcoming Tests and Procedures page plus
    `/mychartcn/api/upcoming-orders/GetUpcomingOrders`. This surfaces orders
    before they become results: labs, imaging, treatments, or other procedures
    a doctor placed on the patient's behalf.

    Returns a dict shaped like `UpcomingOrdersResponse` in
    `openkp.scrapers.upcoming_orders`:

      - `orders`: pending order summaries. Each order carries `id`, `name`,
        ordering provider, ordered/due/expiration dates, scheduling fields,
        comments, and an `instructions_preview`.
      - `total_count`, `group_count`, `provider_count`.
      - `warnings`: non-empty when Kaiser's home feed and detail response do
        not agree.

    Pass an order's `id` to `read_upcoming_order_instructions` for the full
    instruction HTML/text.

    See `docs/research/endpoints/upcoming_orders.md`.
    """
    store = _get_session_store()
    client = KaiserRequest(store)
    response = await fetch_upcoming_orders(client)
    return response.model_dump()


@mcp.tool()
async def read_upcoming_order_instructions(order_id: str) -> dict | None:
    """Read the full instructions for one pending upcoming order.

    Args:
      order_id: The `id` field from `list_upcoming_orders().orders[i]`.

    Returns a dict shaped like `UpcomingOrderInstructions` with the order name,
    provider/group metadata, instruction HTML, instruction plain text, comments,
    and date fields. Returns None if the order id is empty or Kaiser returns a
    valid detail response that does not include that order.

    See `docs/research/endpoints/upcoming_orders.md`.
    """
    store = _get_session_store()
    client = KaiserRequest(store)
    response = await fetch_upcoming_order_instructions(client, order_id)
    return response.model_dump() if response else None


@mcp.tool()
async def request_refill(medication_id: str, confirm: bool = False) -> dict:
    """Request a mail-order refill for one prescription. Two-call confirm pattern.

    **v1 supports mail-order only.** Local pickup is deferred to v2 — see
    `docs/research/endpoints/refill.md` for scope and rationale.

    Args:
      medication_id: The `rx_number` from a `list_medications` result. Must be
        an Rx Kaiser flags as currently fillable; non-fillable Rxs return a
        preview with `can_confirm=False` and a warnings list explaining why.
      confirm: When False (default), perform read-only checks and return a
        `RefillPreview` dict so the user (or Claude on the user's behalf) can
        review medication name, estimated copay, delivery destination, and
        payment-on-file status BEFORE committing. When True, run the full
        cart -> eligibility -> placeorderMail commit pipeline and return an
        `OrderConfirmation` dict.

    Confirm-before-act pattern:
      Call once with `confirm=False` to preview. Read the preview. If the
      `can_confirm` field is True and you want to proceed, call again with
      `confirm=True`. The preview will refuse to commit (raise) if any blocker
      is present (`can_confirm=False`).

    Safety:
      - Every commit-path call writes to `<data dir>/audit.log` (JSONL) before
        and after the Kaiser request.
      - `OPENKP_DRY_RUN=1` in the environment short-circuits the final POST and
        returns a synthetic success `OrderConfirmation` with `dry_run=True`.
        Use this to smoke-test before spending a real refill.
      - Card details (last-4, expiry, wallet token) are NEVER returned through
        the MCP surface and are redacted from the audit log. KP's saved
        payment method is used per KP's own "if a copay is required, this
        payment method will be charged" policy.

    Returns a dict shaped like either `RefillPreview` (when `confirm=False`)
    or `OrderConfirmation` (when `confirm=True`).

    Source: Kaiser's pharmacy BFF microservices on `apims.kaiserpermanente.org`.
    See `docs/research/endpoints/refill.md` for the endpoint map.
    """
    store = _get_session_store()
    cfg = load_config()
    client = KaiserRequest(store)
    result = await _request_refill(
        client,
        medication_id,
        confirm=confirm,
        data_dir=cfg.data_dir,
    )
    return result.model_dump()


@mcp.tool()
async def track_refill_order(order_number: str) -> dict:
    """Look up the status of a refill order placed via `request_refill`.

    Args:
      order_number: The `order_number` field from a `request_refill(confirm=True)`
        OrderConfirmation. Internal Kaiser reference, not the user-facing
        digits a patient might see in printed paperwork.

    Returns a dict shaped like the `RefillOrder` pydantic model in
    `openkp.scrapers.refill`:

    - `order_number`, `order_type` (e.g. "MAIL"), `placer_name`
    - `order_status` (API code: "INPROGRESS", "SHIPPED", "DELIVERED") and
      `status_label` ("In Progress", etc. — the UI-friendly mirror)
    - `placed_at`, `committed_at` (ISO timestamps)
    - `rx_list[]` — each Rx on the order with `rx_status`, `tracking_id`,
      `quantity`, `drug_name`, `pharmacy_phone`, `image_url`, etc.
    - `shipping_address` — full mailing address as Kaiser stored it for the order
    - `payment[]` — card last-4 / type / expiry only (no token, no holder name)
    - `tracking_ids[]` — derived convenience list pulled from `rx_list`,
      empty until at least one Rx ships

    Read-only. No audit log entries.

    Source: `GET /rx-order-management-bff/v1/orderDetails`.
    See `docs/research/endpoints/refill.md`.
    """
    store = _get_session_store()
    client = KaiserRequest(store)
    result = await fetch_refill_order(client, order_number)
    return result.model_dump()


@mcp.tool()
async def list_message_recipients() -> list[dict]:
    """List the providers and pools you can send a non-urgent message to.

    Mirrors the recipient picker in MyChart's "Message your care team" UI.
    Order is whatever Kaiser sends — typically PCP first, then specialists
    with prior visits in alphabetical order. Use the `recipient_id` from a
    returned row when calling `send_message`.

    Returns a list of dicts with `recipient_id`, `display_name`, `role`, and
    `raw` (the verbatim Kaiser row, kept so the send path can echo unknown
    fields back).

    Source: `POST /mychartcn/api/medicaladvicerequests/GetMedicalAdviceRequestRecipients`.
    See `docs/research/endpoints/messages.md` "Send new message" section.
    """
    store = _get_session_store()
    client = KaiserRequest(store)
    recipients = await _list_message_recipients(client)
    return [r.model_dump() for r in recipients]


@mcp.tool()
async def list_message_topics() -> list[dict]:
    """List the valid topic values for `send_message`.

    Returned by Kaiser as the "Reason for Message" dropdown. Verified catalog
    (live, 2026-05-03):

    - `value="97"`,  `title="Test Results"`
    - `value="98"`,  `title="Medication"`
    - `value="99"`,  `title="Visit Follow-Up"`
    - `value="100"`, `title="Upcoming Appointment or Procedure"`
    - `value="101"`, `title="Non-Urgent Medical Advice"`

    Source: `POST /mychartcn/api/medicaladvicerequests/GetSubtopics`.
    """
    store = _get_session_store()
    client = KaiserRequest(store)
    topics = await _list_message_topics(client)
    return [t.model_dump() for t in topics]


@mcp.tool()
async def send_message(
    recipient_id: str,
    topic_value: str,
    subject: str,
    body: str,
    confirm: bool = False,
) -> dict:
    """Send a non-urgent message to a Kaiser provider. Two-call confirm pattern.

    **v1 limits:** No attachments. No reply-to-existing-thread (always starts a
    new conversation). Mirrors MyChart's "Message your care team" form.

    Args:
      recipient_id: The `recipient_id` from a `list_message_recipients` row.
      topic_value: One of the `value` strings from `list_message_topics`,
        e.g. `"100"` for "Upcoming Appointment or Procedure" or `"101"` for
        "Non-Urgent Medical Advice".
      subject: Message subject. Required, non-empty.
      body: Message body. Required, non-empty. Newlines preserved.
      confirm: When False (default), build and return a `MessagePreview`
        without sending. When True, run the full GetComposeId → SaveDraft →
        Send chain and return a `MessageConfirmation`.

    Confirm-before-act pattern:
      Call once with `confirm=False` to preview. Read the preview. If
      `can_confirm` is True and you want to proceed, call again with
      `confirm=True`. The preview will refuse to commit (raise) if any
      blocker is present.

    Safety:
      - Every commit-path call writes to `<data dir>/audit.log` (JSONL) before
        and after the Kaiser request. **Subject and body are NOT logged** —
        only metadata (recipient display name, topic, body length).
      - `OPENKP_DRY_RUN=1` short-circuits the actual Send POST and returns a
        synthetic confirmation with `dry_run=True`. The prep calls
        (GetComposeId, SaveDraft) still run; SaveDraft's draft persists in
        Kaiser's system until the next live send cleans it up.

    Returns a dict shaped like `MessagePreview` (when `confirm=False`) or
    `MessageConfirmation` (when `confirm=True`).

    Source: `POST /mychartcn/api/medicaladvicerequests/{SaveMedicalAdviceRequestDraft, SendMedicalAdviceRequest}`.
    See `docs/research/endpoints/messages.md`.
    """
    store = _get_session_store()
    cfg = load_config()
    client = KaiserRequest(store)
    result = await _send_message(
        client,
        recipient_id=recipient_id,
        topic_value=topic_value,
        subject=subject,
        body=body,
        confirm=confirm,
        data_dir=cfg.data_dir,
    )
    return result.model_dump()


@mcp.tool()
async def list_appointments() -> dict:
    """Return upcoming and in-progress Kaiser appointments.

    Source: Kaiser's `/mychartcn/Visits/VisitsList/LoadUpcoming` endpoint.
    Surfaces every visit Kaiser shows on the Visits landing page's
    "Upcoming" tab — office visits, refill pickups, surgeries, telemedicine,
    in-progress encounters — flattened into one chronologically-ordered
    list (in-progress first, then near-future, then later).

    Returns a dict shaped like the `AppointmentsResponse` pydantic model in
    `openkp.scrapers.appointments`. `instant_iso` is a normalized ISO-8601
    UTC timestamp; `date_display` and `time_display` are Kaiser's
    pre-formatted strings (`"Monday May 18, 2026"`, `"1:50 PM"`). Some
    visit types (notably refills) have `time_display=None`.

    Past visits are NOT included — call `list_past_visits` for those
    (separate endpoint, paginated).

    See `docs/research/endpoints/appointments.md`.
    """
    store = _get_session_store()
    client = KaiserRequest(store)
    response = await fetch_appointments(client)
    return response.model_dump()


@mcp.tool()
async def list_past_visits(
    max_pages: int = 1,
    page_size: int = 50,
    until_iso: str | None = None,
) -> dict:
    """Return past Kaiser visits, paginated newest-first.

    Source: Kaiser's `/mychartcn/Visits/VisitsList/LoadPast` endpoint.
    Surfaces office visits, refill pickups, surgeries, anesthesia events,
    and anything else Kaiser shows on the Visits landing page's "Past" tab.

    Args:
      max_pages: How many pages to walk. Default 1 — at the default
        `page_size=50`, that's ~50 visits per call. Hard-capped at 60.
      page_size: Visits per page. Default 50 (vs Kaiser front-end's
        default of 10). Hard-capped at 78 (highest observed-working value).
        Bigger pages mean fewer round trips but larger response bodies.
      until_iso: Optional stop-walking lower bound, ISO-8601 UTC like
        `"2025-01-01T00:00:00+00:00"`. Walking stops once the oldest
        visit on a page is older than this. The page that crosses the
        threshold is still included; filter `instant_iso` on the returned
        list if you need a strict cutoff.

    Returns a dict shaped like the `PastVisitsResponse` pydantic model in
    `openkp.scrapers.appointments`:

      - `visits`: list of `PastVisit` objects, newest first.
      - `total_count`: len(visits).
      - `pages_walked`: pages actually fetched.
      - `has_more`: True if Kaiser still has older visits we didn't fetch.
      - `oldest_instant_iso`: ISO timestamp of the oldest visit returned.

    Each `PastVisit` carries `instant_iso`, `date_display`, `time_display`,
    `visit_type`, `primary_provider`, `department`, plus past-specific
    flags: `is_canceled`, `is_no_show`, `is_unread` (Kaiser's "new info"
    indicator), `bucket` (`"past6month"` / `"past1year"` / ...),
    `is_telemedicine`, `is_fully_paid`.

    Note: `time_display` is None for some visit types (refills, etc).
    Trust `instant_iso` as the authoritative timestamp.

    Works in proxy (act-for) profiles: confirmed live to follow Kaiser's
    proxy switch.

    See `docs/research/endpoints/appointments.md`.
    """
    response = await _proxy_read(
        lambda client: fetch_past_visits(
            client,
            max_pages=max_pages,
            page_size=page_size,
            until_iso=until_iso,
        )
    )
    return response.model_dump()


@mcp.tool()
async def read_visit_notes(csn: str, include_html: bool = False) -> dict:
    """Return clinical notes + rendered After Visit Summary for one past visit.

    Source: Kaiser's `/mychartcn/api/visit-notes/*` and `/api/report-content/
    LoadReportContent` endpoints. Surfaces what kp.org shows when you click
    into a past visit and open "Notes" or "After Visit Summary" — provider
    progress notes, operative notes, and the AVS instruction sheet.

    Args:
      csn: The `csn` field from a `list_past_visits` row. The same value is
        returned at the top level of a `PastVisit` object as `csn`.
      include_html: Also return each note's raw HTML in `content_html`.
        Off by default: the HTML repeats the text with markup and can make
        a hospital stay's response many times larger. `content_html` is
        null when off.

    Returns a dict shaped like the `VisitNotesResponse` pydantic model in
    `openkp.scrapers.visit_notes`. Each `VisitNote` carries:

      - `note_type` — "Progress Notes", "Operative Note", "After Visit
        Summary", etc.
      - `iso` — note timestamp (ISO-8601 with Kaiser's offset).
      - `is_addendum`, `is_sensitive`, `provider_name`.
      - `content_text` — HTML-stripped plain text. Read this for content.
      - `content_html` — raw Epic-rendered HTML, only with `include_html=True`.

    The `after_visit_summary` field, when populated, is the rendered AVS
    content (synthetic note-shaped object). `avs_pdf_dcs_id` is the handle
    you'd pass to `download_visit_avs_pdf` for the canonical PDF, and
    `avs_pdf_available` mirrors whether the PDF download path is viable.

    Some visit types (refills, walk-ins) have no clinical notes AND no AVS;
    expect both `notes=[]` and `after_visit_summary=None` in that case.

    Hospital stays come back with `visit_type: "Hospital stay"`,
    `encounter_type: "inpatient"`, and `is_admission_active`. While the
    stay is active, notes keep arriving.

    Works in proxy (act-for) profiles. Kaiser scopes the visit id to the
    active chart (confirmed live: another chart's visit id is refused).

    See `docs/research/endpoints/visit_notes.md`.
    """
    response = await _proxy_read(lambda client: fetch_visit_notes(client, csn))
    out = response.model_dump()
    if not include_html:
        for note in out.get("notes") or []:
            note["content_html"] = None
        if out.get("after_visit_summary"):
            out["after_visit_summary"]["content_html"] = None
    return out


@mcp.tool()
async def download_visit_avs_pdf(csn: str) -> dict:
    """Download the canonical After Visit Summary PDF for one past visit.

    Saves to `<data dir>/downloads/` (default `~/.openkp/downloads/`). Same pattern as `download_lab_result_pdf`
    and `download_message_attachment` — bytes are NOT returned through MCP.

    Args:
      csn: The `csn` field from a `list_past_visits` row.

    Returns a dict shaped like `AvsPdfDownload` with `status` being one of:
      - "downloaded"        — saved, `path` holds the local filesystem path.
      - "no_pdf_available"  — visit has no AVS (refills, etc).
      - "error"             — `reason` holds a short explanation.

    Works in proxy (act-for) profiles, saving into that profile's own
    downloads folder. If the chart check after the download fails, the
    saved file is removed.

    See `docs/research/endpoints/visit_notes.md`.
    """
    outcome = await _proxy_download(
        lambda client: _download_visit_avs_pdf(
            client, csn, download_dir=_downloads_dir(client.session_store)
        )
    )
    return outcome.model_dump()


# --- TODO: remaining Phase 2 read tools ----------------------------------------
#
# Phase 3 writes:
#   request_refill           ✅ shipped 2026-04-25 — mail-only, see refill.md
#   send_message             ✅ shipped 2026-05-03, see messages.md
# Phase 3 reads:
#   track_refill_order       ✅ shipped 2026-04-27, see refill.md
# Phase 3 not yet started:
# - reply_to_message(message_id, body)
# - book_appointment(provider_id, slot_id)
# ---------------------------------------------------------------------------------


# httpx logs every request URL at INFO. Some URLs carry identifiers, such as
# the proxy switch's eid (a dependent's internal Kaiser id), so keep the HTTP
# libraries at WARNING whatever OPENKP_LOG_LEVEL says.
QUIET_LOGGERS = ("httpx", "httpcore")


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def main() -> None:
    """CLI entry point. Called by the `openkp` script defined in pyproject.toml."""
    cfg = load_config()
    _configure_logging(cfg.log_level)
    logger.info("OpenKP %s starting MCP server (stdio)", __version__)
    mcp.run()


if __name__ == "__main__":
    main()
