"""End-to-end tests against a mocked Enable Banking API."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import jwt
import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.enable_banking.api import normalize_pem, parse_redirect, pick_balance
from custom_components.enable_banking.const import DOMAIN, OPT_SHARES

API = "https://api.enablebanking.com"
APP_ID = "11111111-2222-4333-8444-555555555555"
IBAN = "ES1234567890123456789012"


def _mock_api(aioclient_mock, *, balances_status=200):
    aioclient_mock.get(
        f"{API}/application",
        json={"name": "Patrimonio", "kid": APP_ID, "environment": "PRODUCTION",
              "redirect_urls": ["https://localhost/"], "active": True},
    )
    aioclient_mock.get(
        f"{API}/aspsps",
        params={"country": "ES", "psu_type": "personal"},
        json={"aspsps": [
            {"name": "Ibercaja Banco", "country": "ES", "maximum_consent_validity": 15552000,
             "logo": "https://enablebanking.com/brands/ES/Ibercaja/"},
            {"name": "Revolut", "country": "ES", "maximum_consent_validity": 7776000},
        ]},
    )
    aioclient_mock.get(
        "https://itunes.apple.com/search",
        params={"term": "ibercaja", "country": "es", "entity": "software", "limit": "15"},
        json={"results": [
            {"trackName": "Ibercaja Empresas", "sellerName": "Ibercaja Banco, S.A.", "genreIds": ["6015"],
             "userRatingCount": 900, "artworkUrl512": "https://is1-ssl.mzstatic.com/image/thumb/b/512x512bb.jpg"},
            {"trackName": "Ibercaja", "sellerName": "Ibercaja Banco, S.A.", "genreIds": ["6015", "6000"],
             "userRatingCount": 45000, "artworkUrl512": "https://is1-ssl.mzstatic.com/image/thumb/a/512x512bb.jpg"},
            {"trackName": "Caja Puzzle", "sellerName": "Games Ltd", "genreIds": ["6014"],
             "userRatingCount": 99000, "artworkUrl512": "https://is1-ssl.mzstatic.com/image/thumb/g/512x512bb.jpg"},
        ]},
    )
    aioclient_mock.get(
        "https://is1-ssl.mzstatic.com/image/thumb/a/256x256bb.png",
        content=b"\x89PNG", headers={"Content-Type": "image/png"},
    )
    aioclient_mock.post(f"{API}/auth", json={"url": "https://bank.example/login?x=1", "authorization_id": "a1"})
    aioclient_mock.post(
        f"{API}/sessions",
        json={
            "session_id": "s-1",
            "aspsp": {"name": "Ibercaja Banco", "country": "ES"},
            "psu_type": "personal",
            "access": {"valid_until": (dt_util.utcnow() + timedelta(days=170)).isoformat()},
            "accounts": [{
                "uid": "uid-1", "identification_hash": "hash-1", "currency": "EUR",
                "account_id": {"iban": IBAN}, "name": "Ana García López",
            }],
        },
    )
    # Most specific mock first: the mock matches on a subset of the query.
    aioclient_mock.get(
        f"{API}/accounts/uid-1/transactions",
        params={"date_from": (dt_util.now().date() - timedelta(days=730)).isoformat(), "continuation_key": "page2"},
        json={"transactions": [
            {"transaction_amount": {"currency": "EUR", "amount": "12.00"}, "credit_debit_indicator": "DBIT",
             "status": "PDNG", "booking_date": "2026-10-23", "creditor": {"name": "SPOTIFY"}},
        ]},
    )
    aioclient_mock.get(
        f"{API}/accounts/uid-1/transactions",
        params={"date_from": (dt_util.now().date() - timedelta(days=730)).isoformat()},
        json={
            "transactions": [
                {"entry_reference": "e1", "transaction_amount": {"currency": "EUR", "amount": "54.20"},
                 "credit_debit_indicator": "DBIT", "status": "BOOK", "booking_date": "2026-10-20",
                 "creditor": {"name": "MERCADONA S.A."}, "remittance_information": ["COMPRA TARJ. MERCADONA"],
                 "merchant_category_code": "5411"},
                {"transaction_amount": {"currency": "EUR", "amount": "300.00"},
                 "credit_debit_indicator": "CRDT", "status": "BOOK", "booking_date": "2026-10-21",
                 "debtor": {"name": "García López Ana"}, "debtor_account": {"iban": "ES7600000000000000000001"},
                 "remittance_information": ["Traspaso"]},
            ],
            "continuation_key": "page2",
        },
    )
    if balances_status == 200:
        aioclient_mock.get(
            f"{API}/accounts/uid-1/balances",
            json={"balances": [
                {"balance_type": "ITAV", "balance_amount": {"currency": "EUR", "amount": "999.00"}},
                {"balance_type": "CLBD", "balance_amount": {"currency": "EUR", "amount": "1234.56"},
                 "reference_date": "2026-10-23"},
            ]},
        )
    else:
        aioclient_mock.get(f"{API}/accounts/uid-1/balances", status=balances_status,
                           text='{"error": "EXPIRED_SESSION"}')


async def _run_flow(hass: HomeAssistant, pem: str, share: float = 50):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "credentials"

    # Line breaks collapsed into spaces, as a phone paste sometimes does.
    flattened = pem.replace("\n", " ")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"private_key": flattened, "app_id": APP_ID}
    )
    assert result["step_id"] == "bank", result

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"bank": "Ibercaja Banco"})
    assert result["step_id"] == "authorize", result
    assert result["description_placeholders"]["url"] == "https://bank.example/login?x=1"

    flow = hass.config_entries.flow._progress[result["flow_id"]]
    state = flow._state

    bad = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"redirect_url": "https://localhost/?state=wrong&code=abc"}
    )
    assert bad["errors"] == {"base": "state_mismatch"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"redirect_url": f"https://localhost/?state={state}&code=abc"}
    )
    assert result["step_id"] == "shares", result
    label = next(iter(result["data_schema"].schema))
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {str(label): share})
    return result


async def test_full_flow_and_sensor(hass: HomeAssistant, aioclient_mock, pem) -> None:
    _mock_api(aioclient_mock)
    result = await _run_flow(hass, pem, share=50)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Ibercaja Banco"
    assert result["options"] == {OPT_SHARES: {"hash-1": 50.0}}
    entry = result["result"]
    await hass.async_block_till_done()

    states = [s for s in hass.states.async_all("sensor") if s.attributes.get("currency")]
    assert len(states) == 1, [s.entity_id for s in hass.states.async_all()]
    state = states[0]
    assert float(state.state) == 1234.56  # CLBD preferred over ITAV
    assert state.attributes["my_share"] == 617.28
    assert state.attributes["share_percent"] == 50.0
    assert state.attributes["iban"] == "ES12 •••• 9012"
    assert state.attributes["bank"] == "Ibercaja Banco"
    assert state.attributes["account"] == "Cuenta ··9012"
    assert state.attributes["unit_of_measurement"] == "EUR"
    assert state.attributes["entity_picture"] == "https://is1-ssl.mzstatic.com/image/thumb/a/256x256bb.png"
    assert state.attributes["logo_app"] == "Ibercaja"

    # The JWT is signed with the uploaded key and carries the app id as kid.
    auth_header = next(h for (_, _, _, h) in aioclient_mock.mock_calls if h and "Authorization" in h)
    token = auth_header["Authorization"].split()[1]
    assert jwt.get_unverified_header(token)["kid"] == APP_ID

    # Second bank reuses the stored credentials and goes straight to the bank list.
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["step_id"] == "bank"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"bank": "Ibercaja Banco"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"

    # Options flow changes the share.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    label = next(iter(result["data_schema"].schema))
    result = await hass.config_entries.options.async_configure(result["flow_id"], {str(label): 100})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    state = hass.states.get(state.entity_id)
    assert state.attributes["my_share"] == 1234.56


async def test_expired_session_starts_reauth(hass: HomeAssistant, aioclient_mock, pem) -> None:
    _mock_api(aioclient_mock, balances_status=401)
    result = await _run_flow(hass, pem)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)


async def test_rate_limit_keeps_cached_balance(hass: HomeAssistant, aioclient_mock, pem) -> None:
    _mock_api(aioclient_mock)
    result = await _run_flow(hass, pem, share=100)
    await hass.async_block_till_done()
    entry = result["result"]
    coordinator = entry.runtime_data

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API}/accounts/uid-1/balances", status=429,
                       text='{"error": "ASPSP_RATE_LIMIT_EXCEEDED"}')
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    states = [s for s in hass.states.async_all("sensor") if s.attributes.get("currency")]
    assert float(states[0].state) == 1234.56
    assert states[0].attributes["stale"] is True


async def test_helpers(pem) -> None:
    assert normalize_pem(pem.replace("\n", " ")) == normalize_pem(pem)
    assert parse_redirect("https://localhost/?state=s&code=c") == {"state": "s", "code": "c"}
    assert pick_balance([{"balance_type": "XPCD"}, {"balance_type": "ITBD"}])["balance_type"] == "ITBD"
    assert pick_balance([{"balance_type": "OTHR"}])["balance_type"] == "OTHR"
    assert pick_balance([]) is None


async def test_upload_pem_derives_app_id(hass: HomeAssistant, aioclient_mock, pem) -> None:
    _mock_api(aioclient_mock)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch(
        "custom_components.enable_banking.config_flow._read_upload",
        return_value=(pem, f"{APP_ID}.pem"),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"pem_file": "0b1c2d3e-0000-4000-8000-000000000001"})
    assert result["step_id"] == "bank", result


async def test_missing_key_error(hass: HomeAssistant, aioclient_mock, pem) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"app_id": APP_ID})
    assert result["errors"] == {"base": "missing_key"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"private_key": "not a key", "app_id": APP_ID}
    )
    assert result["errors"] == {"base": "invalid_key"}


async def test_transactions_endpoint(
    hass: HomeAssistant, aioclient_mock, pem, hass_client, hass_owner_user
) -> None:
    _mock_api(aioclient_mock)
    result = await _run_flow(hass, pem, share=50)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    # Admins that are not the owner are refused.
    admin = await hass_client()
    resp = await admin.get("/api/enable_banking/transactions")
    assert resp.status == 403

    refresh = await hass.auth.async_create_refresh_token(hass_owner_user, "https://example.com/app")
    client = await hass_client(hass.auth.async_create_access_token(refresh))
    resp = await client.get("/api/enable_banking/transactions")
    assert resp.status == 200
    body = await resp.json()
    assert body["accounts"][0]["share_percent"] == 50.0
    assert body["accounts"][0]["entity_id"].startswith("sensor.")
    txs = body["transactions"]
    assert [t["status"] for t in txs] == ["PDNG", "BOOK", "BOOK"]
    assert txs[0]["amount"] == -12.0 and txs[0]["counterparty"] == "SPOTIFY"
    assert txs[1]["amount"] == 300.0 and txs[1]["internal"] is True
    assert txs[1]["counterparty_iban"] == "ES76 •••• 0001"
    assert txs[2]["amount"] == -54.2 and txs[2]["internal"] is False and txs[2]["mcc"] == "5411"
    assert txs[2]["id"] == "r:e1"
    assert body["banks"][0]["ok"] is True and body["banks"][0]["valid_until"]

    resp = await client.get("/api/enable_banking/transactions?since=2026-10-21")
    assert len((await resp.json())["transactions"]) == 2
    resp = await client.get("/api/enable_banking/transactions?since=nope")
    assert resp.status == 400

    # A second refresh inside the interval does not read transactions again.
    calls = sum(1 for c in aioclient_mock.mock_calls if "/transactions" in str(c[1]))
    await result["result"].runtime_data.async_refresh()
    assert sum(1 for c in aioclient_mock.mock_calls if "/transactions" in str(c[1])) == calls


def test_merge_replaces_pending():
    from datetime import date

    from custom_components.enable_banking import transactions as t

    booked = t.normalize({"entry_reference": "a", "transaction_amount": {"amount": "5"},
                          "credit_debit_indicator": "DBIT", "booking_date": "2026-10-01"}, "EUR")
    pending = t.normalize({"transaction_amount": {"amount": "7"}, "credit_debit_indicator": "DBIT",
                           "status": "PDNG", "booking_date": "2026-10-02"}, "EUR")
    first = t.merge(None, [booked, pending], today=date(2026, 10, 3), keep_days=1100)
    assert len(first["booked"]) == 1 and len(first["pending"]) == 1
    second = t.merge(first, [], today=date(2026, 10, 3), keep_days=1100)
    assert len(second["booked"]) == 1 and second["pending"] == []
    assert t.last_booked_date(second) == date(2026, 10, 1)
    old = t.merge(first, [], today=date(2030, 1, 1), keep_days=30)
    assert old["booked"] == {}


def test_account_label_product_codes():
    from custom_components.enable_banking.util import account_label

    iban = "ES0000000000000000004321"
    assert account_label({"product": "CHECKING_ACCOUNT", "iban": iban}) == "Cuenta corriente ··4321"
    assert account_label({"product": "XYZ_123", "iban": iban}) == "Cuenta ··4321"
    assert account_label({"product": "Cuenta Online", "iban": iban}) == "Cuenta Online ··4321"
    assert account_label({"iban": iban}) == "Cuenta ··4321"


def test_daily_closing_balances() -> None:
    from datetime import date

    from custom_components.enable_banking.history import daily_closing_balances

    today = date(2026, 10, 23)
    booked = [
        {"date": "2026-10-22", "amount": -50.0},
        {"date": "2026-10-20", "amount": 1000.0},
        {"date": "2026-10-20", "amount": -20.0},
        {"date": "2026-10-23", "amount": -5.0},
    ]
    balances = daily_closing_balances(925.0, booked, today)
    # Today 925; before today's −5 → 930 at the close of the 22nd; before −50 → 980
    assert balances[date(2026, 10, 22)] == 930.0
    assert balances[date(2026, 10, 21)] == 980.0
    assert balances[date(2026, 10, 20)] == 980.0
    # The day before the oldest movement: before +1000 and −20
    assert balances[date(2026, 10, 19)] == 0.0
    assert min(balances) == date(2026, 10, 19)
    assert date(2026, 10, 23) not in balances
    assert daily_closing_balances(10.0, [], today) == {}


def test_statistic_rows_stop_before_the_first_recorded_hour() -> None:
    from datetime import date, datetime, timezone

    from custom_components.enable_banking.history import statistic_rows

    balances = {date(2026, 10, 19): 0.0, date(2026, 10, 20): 980.0, date(2026, 10, 21): 980.0}
    before = datetime(2026, 10, 20, 12, tzinfo=timezone.utc)
    rows = statistic_rows(balances, before, anchor_state=930.0, anchor_sum=10.0)
    assert [r["state"] for r in rows] == [0.0, 980.0]
    # Sums continue backwards from the first recorded row (state 930, sum 10)
    assert [r["sum"] for r in rows] == [-920.0, 60.0]
    assert all(r["start"] < before for r in rows)


async def test_new_login_reads_two_years(hass: HomeAssistant, aioclient_mock, pem) -> None:
    """A renewed access (new session) reads two years back right away, once."""
    _mock_api(aioclient_mock)
    result = await _run_flow(hass, pem)
    entry = result["result"]
    await hass.async_block_till_done()
    two_years = (dt_util.now().date() - timedelta(days=730)).isoformat()

    def deep_reads() -> int:
        return sum(
            1 for c in aioclient_mock.mock_calls
            if "/transactions" in str(c[1]) and f"date_from={two_years}" in str(c[1]) and "strategy=longest" in str(c[1])
        )

    first = deep_reads()
    assert first >= 1  # the first connection also asks for two years

    # Same login: a refresh does not read again (twice a day only).
    coordinator = entry.runtime_data
    await coordinator.async_refresh()
    assert deep_reads() == first

    # Renewed access: a new session id makes the next refresh read two years again.
    hass.config_entries.async_update_entry(entry, data={**entry.data, "session_id": "s-2"})
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    assert deep_reads() > first
    assert entry.runtime_data._tx["session_id"] == "s-2"


async def test_reconfigure_offers_a_new_login(hass: HomeAssistant, aioclient_mock, pem) -> None:
    _mock_api(aioclient_mock)
    result = await _run_flow(hass, pem)
    entry = result["result"]
    await hass.async_block_till_done()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "authorize", result
    flow = hass.config_entries.flow._progress[result["flow_id"]]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"redirect_url": f"https://localhost/?state={flow._state}&code=abc"}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"


def test_own_accounts_and_bank_code() -> None:
    from custom_components.enable_banking.transactions import OwnAccounts, bank_code

    own = OwnAccounts({"ES0000000000000000004321"}, ["Ana María García López", "Cuenta corriente"])
    assert own.is_internal({"counterparty": "GARCIA LOPEZ ANA MARIA"})
    assert own.is_internal({"counterparty": "Ana García López"})  # three words in common
    assert not own.is_internal({"counterparty": "Ana García"})
    assert not own.is_internal({"counterparty": "Mercadona"})
    assert own.is_internal({"counterparty": None, "counterparty_iban": "ES00 0000 0000 0000 0000 4321"})
    assert bank_code("ES91 1544 0000 1234 5678 9012") == "1544"
    assert bank_code("DE89370400440532013000") == "37040044"
    assert bank_code(None) is None and bank_code("ES12") is None


def test_match_pairs_finds_transfers_between_accounts() -> None:
    from custom_components.enable_banking.ledger import match_pairs

    items = [
        {"id": "a", "_account": "tr", "amount": -600.0, "currency": "EUR", "date": "2026-10-04"},
        {"id": "b", "_account": "ib", "amount": 600.0, "currency": "EUR", "date": "2026-10-06"},
        {"id": "c", "_account": "ib", "amount": 600.0, "currency": "EUR", "date": "2026-10-20"},  # too late
        {"id": "d", "_account": "rv", "amount": -25.0, "currency": "EUR", "date": "2026-10-05"},
        {"id": "e", "_account": "rv", "amount": 25.0, "currency": "EUR", "date": "2026-10-05"},  # same account
        {"id": "f", "_account": "tr", "amount": -50.0, "currency": "EUR", "date": "2026-10-10"},
        {"id": "g", "_account": "rv", "amount": 50.0, "currency": "EUR", "date": "2026-10-13"},
        {"id": "h", "_account": "ib", "amount": 50.0, "currency": "EUR", "date": "2026-10-11"},  # closer one wins
    ]
    pairs = match_pairs(items)
    assert pairs["a"] == "b" and pairs["b"] == "a"
    assert "c" not in pairs and "d" not in pairs and "e" not in pairs
    assert pairs["f"] == "h" and "g" not in pairs


async def test_audit_service_for_admins_only(
    hass: HomeAssistant, aioclient_mock, pem, hass_admin_user, hass_read_only_user
) -> None:
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    _mock_api(aioclient_mock)
    await _run_flow(hass, pem)
    await hass.async_block_till_done()

    result = await hass.services.async_call(
        DOMAIN, "audit", {"days": 1100}, blocking=True, return_response=True,
        context=Context(user_id=hass_admin_user.id),
    )
    txs = result["transactions"]
    assert txs and all("internal" in t for t in txs)
    # The 300 € from the holder's own name counts as a transfer between own accounts.
    own = [t for t in txs if t["amount"] == 300.0]
    assert own and own[0]["internal"] == "name"
    assert "iban" not in str(result).lower() or "ES12" not in str(result)

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "audit", {}, blocking=True, return_response=True,
            context=Context(user_id=hass_read_only_user.id),
        )


def test_own_iban_on_the_other_side_is_ignored() -> None:
    from custom_components.enable_banking.transactions import OwnAccounts

    own = OwnAccounts({"ES0000000000000000004321", "ES1111111111111111111111"}, ["Ana García López"])
    # Ibercaja-style: a salary arrives with the account's own IBAN as "debtor".
    salary = {"counterparty": None, "counterparty_iban": "ES0000000000000000004321", "amount": 1450.0}
    assert own.reason(salary, "ES0000000000000000004321") is None
    # A real transfer from the other connected account still counts.
    transfer = {"counterparty": None, "counterparty_iban": "ES1111111111111111111111", "amount": 600.0}
    assert own.reason(transfer, "ES0000000000000000004321") == "iban"


def test_card_payments_and_bizum_never_pair() -> None:
    from custom_components.enable_banking.ledger import match_pairs

    items = [
        {"id": "a", "_account": "ib", "amount": -50.0, "currency": "EUR", "date": "2026-10-04",
         "description": "TARJETA VISA MERCADONA"},
        {"id": "b", "_account": "rv", "amount": 50.0, "currency": "EUR", "date": "2026-10-05",
         "description": "Bizum payment from: Alex"},
        {"id": "c", "_account": "tr", "amount": -50.0, "currency": "EUR", "date": "2026-10-05"},
        {"id": "d", "_account": "rv", "amount": 50.0, "currency": "EUR", "date": "2026-10-06",
         "description": "Payment from someone", "bank_code": "TOPUP"},
    ]
    pairs = match_pairs(items)
    assert "a" not in pairs and "b" not in pairs
    assert pairs["c"] == "d"


def test_card_top_up_pairs() -> None:
    from custom_components.enable_banking.ledger import match_pairs

    items = [
        {"id": "a", "_account": "ib", "amount": -100.0, "currency": "EUR", "date": "2026-10-04",
         "description": "TARJETA VISA REVOLUT**1234"},
        {"id": "b", "_account": "rv", "amount": 100.0, "currency": "EUR", "date": "2026-10-04",
         "description": "Top-Up by *1234", "bank_code": "TOPUP"},
    ]
    assert match_pairs(items) == {"a": "b", "b": "a"}


async def test_read_history_service(hass: HomeAssistant, aioclient_mock, pem, hass_admin_user, hass_read_only_user) -> None:
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    _mock_api(aioclient_mock)
    await _run_flow(hass, pem)
    await hass.async_block_till_done()

    # The mock data is all recent, so the other ways of asking are tried too.
    aioclient_mock.get(f"{API}/accounts/uid-1/transactions", json={"transactions": []})

    result = await hass.services.async_call(
        DOMAIN, "read_history", {}, blocking=True, return_response=True,
        context=Context(user_id=hass_admin_user.id),
    )
    bank = result["banks"][0]
    attempts = bank["accounts"][0]["attempts"]
    assert attempts[0]["way"] == "longest_730" and attempts[0]["read"] >= 1
    assert [a["way"] for a in attempts] == ["longest_730", "longest", "default_365"]
    assert IBAN not in str(result)  # masked

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "read_history", {}, blocking=True, return_response=True,
            context=Context(user_id=hass_read_only_user.id),
        )


def test_holder_name_in_the_concept() -> None:
    from custom_components.enable_banking.transactions import OwnAccounts

    own = OwnAccounts(set(), ["GARCIA LOPEZ ANA MARIA"])
    sent = {"counterparty": None, "description": "TRANSFERENCIA OTRA ENTIDAD . ORDEN: ANA MARIA GARCIA LOPEZ"}
    hyphen = {"counterparty": None, "description": "TRANSFERENCIA OTRA ENTIDAD ANA MARIA GARCIA LOPEZ ANA-MARIA GARCIA LOPEZ"}
    partner = {"counterparty": None, "description": "TRANSFERENCIA OTRA ENTIDAD AHORROS . BENEF: LUCIA"}
    card = {"counterparty": None, "description": "TARJETA VISA ANA MARIA GARCIA LOPEZ SHOP"}
    assert own.reason(sent) == "name" and own.reason(hyphen) == "name"
    assert own.reason(partner) is None and own.reason(card) is None


async def test_import_statement(hass: HomeAssistant, aioclient_mock, pem, hass_admin_user) -> None:
    from homeassistant.core import Context

    _mock_api(aioclient_mock)
    await _run_flow(hass, pem)
    await hass.async_block_till_done()
    entity_id = next(s.entity_id for s in hass.states.async_all("sensor") if s.attributes.get("share_percent") is not None)
    rows = [
        {"date": "2026-09-01", "amount": 100, "description": "Payment from Ana", "bank_code": "TOPUP"},
        {"date": "2026-09-02", "amount": -5.5, "description": "Cafe"},
        {"date": "2026-09-02", "amount": -5.5, "description": "Cafe"},  # same coffee twice: both kept
        {"date": "2026-10-21", "amount": 300, "description": "Traspaso"},  # already read from the bank
        {"date": "bad", "amount": 1},
    ]
    call = lambda: hass.services.async_call(  # noqa: E731
        DOMAIN, "import_statement", {"account": entity_id, "transactions": rows},
        blocking=True, return_response=True, context=Context(user_id=hass_admin_user.id),
    )
    result = await call()
    assert result["imported"] == 3 and result["from"] == "2026-09-01" and result["to"] == "2026-09-02"
    again = await call()
    assert again["imported"] == 0 and again["already_there"] == 3


def test_identical_movements_keep_their_own_ids() -> None:
    from custom_components.enable_banking.transactions import normalize_all

    bare = {"transaction_amount": {"currency": "EUR", "amount": "763.37"}, "credit_debit_indicator": "DBIT",
            "status": "BOOK", "booking_date": "2026-10-08"}
    txs = normalize_all([bare, dict(bare), dict(bare)], "EUR")
    ids = [t["id"] for t in txs]
    assert len(set(ids)) == 3 and ids[1] == ids[0] + "#1" and ids[2] == ids[0] + "#2"


def test_statement_completes_and_recovers() -> None:
    from custom_components.enable_banking.transactions import enrich, from_statement, merge, normalize_all
    from datetime import date as d

    bare = {"transaction_amount": {"currency": "EUR", "amount": "763.37"}, "credit_debit_indicator": "DBIT",
            "status": "BOOK", "booking_date": "2026-10-08"}
    stored = merge(None, normalize_all([bare], "EUR"), today=d(2026, 10, 23), keep_days=1100)["booked"]
    rows = from_statement([{"date": "2026-10-08", "amount": -763.37, "description": "BRITISH AWYS", "bank_code": "CARD"}] * 4, "EUR", None)
    enriched, added = enrich(stored, rows)
    assert (enriched, added) == (1, 3) and len(stored) == 4
    assert all(t["description"] == "BRITISH AWYS" for t in stored.values())
    # The next read (now with distinct ids) keeps the details.
    again = merge({"booked": stored}, normalize_all([bare] * 4, "EUR"), today=d(2026, 10, 23), keep_days=1100)["booked"]
    assert len(again) == 4 and all(t["description"] == "BRITISH AWYS" for t in again.values())


def test_bank_app_icon_choice() -> None:
    from custom_components.enable_banking.logo import bank_words, icon_url, pick_app

    assert bank_words("Ibercaja Banco") == "ibercaja"
    assert bank_words("Trade Republic") == "trade republic"
    results = [
        {"trackName": "Revolut Business", "sellerName": "Revolut Ltd", "genreIds": ["6015"], "userRatingCount": 3000,
         "artworkUrl512": "https://x/b/512x512bb.jpg"},
        {"trackName": "Revolut: Send, spend and save", "sellerName": "Revolut Ltd", "genreIds": ["6015"],
         "userRatingCount": 200000, "artworkUrl512": "https://x/r/512x512bb.jpg"},
        {"trackName": "Revolution Idle", "sellerName": "Clicker Co", "genreIds": ["6014"], "userRatingCount": 500000,
         "artworkUrl512": "https://x/g/512x512bb.jpg"},
    ]
    app = pick_app(results, "Revolut")
    assert app["trackName"].startswith("Revolut: ")
    assert icon_url(app) == "https://x/r/256x256bb.png"
    # A namesake publisher outside Finance, or no match at all: no icon.
    assert pick_app(results[2:], "Revolut") is None
    trade = [{"trackName": "Trade Republic: Broker & Bank", "sellerName": "Trade Republic Bank GmbH",
              "genreIds": ["6015"], "artworkUrl512": "https://x/t/512x512bb.jpg"},
             {"trackName": "Trade Simulator", "sellerName": "Republic Games", "genreIds": ["6015"],
              "artworkUrl512": "https://x/s/512x512bb.jpg"}]
    assert pick_app(trade, "Trade Republic")["sellerName"] == "Trade Republic Bank GmbH"


def test_payment_in_another_currency_keeps_where_and_how_much() -> None:
    from custom_components.enable_banking import transactions as t

    raw = {
        "transaction_amount": {"amount": "43.93", "currency": "EUR"},
        "credit_debit_indicator": "DBIT",
        "booking_date": "2026-09-28",
        "creditor": {"name": "Shop", "postal_address": {"country": "us"}},
        "exchange_rate": {"unit_currency": "USD", "instructed_amount": {"amount": "51.40", "currency": "USD"}},
        "entry_reference": "x1",
    }
    tx = t.normalize(raw, "EUR")
    assert tx["original_currency"] == "USD"
    assert tx["original_amount"] == 51.4
    assert tx["country"] == "US"
    public = t.public(tx, account="a", bank="b", share=100, internal=False)
    assert public["original_currency"] == "USD" and public["country"] == "US"
    # In the account's own currency: nothing extra.
    plain = t.normalize({**raw, "exchange_rate": None, "creditor": {"name": "Shop"}, "entry_reference": "x2"}, "EUR")
    assert "original_currency" not in plain and "country" not in plain


def test_bank_status_says_when_to_renew() -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.enable_banking.ledger import bank_status

    later = (dt_util.utcnow() + timedelta(days=20)).isoformat()
    gone = (dt_util.utcnow() - timedelta(days=1)).isoformat()
    ok = bank_status("Ibercaja", later, True, "2026-11-02T08:00:00+00:00")
    assert ok["ok"] is True and ok["valid_until"].startswith(later[:10]) and ok["bank"] == "Ibercaja"
    assert bank_status("Ibercaja", gone, True, None)["ok"] is False
    assert bank_status("Revolut", None, False, None)["ok"] is False
    assert bank_status("Revolut", None, True, None)["valid_until"] is None


def _row(reference, amount, day, text, indicator="DBIT"):
    row = {"transaction_amount": {"currency": "EUR", "amount": str(amount)}, "credit_debit_indicator": indicator,
           "status": "BOOK", "booking_date": day, "remittance_information": [text]}
    if reference is not None:
        row["entry_reference"] = reference
    return row


def test_a_placeholder_reference_is_no_reference() -> None:
    """A bank that sends "0" as the reference of every movement: ids go by
    content, never by the position in the read."""
    from custom_components.enable_banking.transactions import normalize_all

    read = [_row("0", "7.20", "2026-03-10", "TARJETA PANADERIA SOL"), _row("0", "31.05", "2026-03-10", "TARJETA FERRETERIA LUNA")]
    first = {t["description"]: t["id"] for t in normalize_all(read, "EUR")}
    assert all(i.startswith("h:") for i in first.values()) and len(set(first.values())) == 2
    # A new movement on top moves nothing: each keeps its id.
    again = {t["description"]: t["id"] for t in normalize_all([_row("0", "3.00", "2026-03-11", "TARJETA KIOSCO")] + read, "EUR")}
    assert all(again[text] == first[text] for text in first)
    # Other spellings of "no reference", and a real one.
    ids = [t["id"] for t in normalize_all([_row("000000", "1", "2026-03-10", "A"), _row(" ", "2", "2026-03-10", "B"),
                                           _row("7001", "3", "2026-03-10", "C")], "EUR")]
    assert ids[0].startswith("h:") and ids[1].startswith("h:") and ids[2] == "r:7001"
    # One reference on different movements of a read identifies none of them.
    shared = normalize_all([_row("NOTPROVIDED", "1", "2026-03-10", "A"), _row("NOTPROVIDED", "2", "2026-03-10", "B")], "EUR")
    assert all(t["id"].startswith("h:") for t in shared)


def test_a_read_without_references_repeats_nothing() -> None:
    from datetime import date as d

    from custom_components.enable_banking.transactions import merge, normalize_all

    def read(*rows):
        return normalize_all(list(rows), "EUR")

    today = d(2026, 3, 12)
    good = read(_row("7001", "7.20", "2026-03-10", "TARJETA PANADERIA SOL"),
                _row("7002", "1500.00", "2026-03-10", "NOMINA MARZO", "CRDT"),
                _row("7003", "2.10", "2026-03-11", "TARJETA CAFE NORTE"),
                _row("7004", "2.10", "2026-03-11", "TARJETA CAFE NORTE"),
                _row("7005", "40.00", "2026-03-11", "TRANSFERENCIA DE EMPRESA X 99887766554433 REF", "CRDT"))
    stored = merge(None, good, today=today, keep_days=1100)
    assert len(stored["booked"]) == 5
    # The same movements again, all with reference "0" (and the transfer worded another way).
    bad = read(_row("0", "7.20", "2026-03-10", "TARJETA PANADERIA SOL"),
               _row("0", "1500.00", "2026-03-10", "NOMINA MARZO", "CRDT"),
               _row("0", "2.10", "2026-03-11", "TARJETA CAFE NORTE"),
               _row("0", "2.10", "2026-03-11", "TARJETA CAFE NORTE"),
               _row("0", "40.00", "2026-03-11", "TRANSFERENCIA DE EMPRESA X 0001 99887766554433", "CRDT"))
    after = merge(stored, bad, today=today, keep_days=1100)
    assert sorted(after["booked"]) == sorted(stored["booked"])
    # A movement first seen without a reference stays, once, until its reference comes.
    newer = merge(after, bad + read(_row("0", "9.99", "2026-03-12", "TARJETA LIBRERIA")), today=today, keep_days=1100)
    assert len(newer["booked"]) == 6
    again = merge(newer, bad + read(_row("0", "9.99", "2026-03-12", "TARJETA LIBRERIA")), today=today, keep_days=1100)
    assert len(again["booked"]) == 6
    final = merge(again, good + read(_row("7006", "9.99", "2026-03-12", "TARJETA LIBRERIA")), today=today, keep_days=1100)
    assert len(final["booked"]) == 6 and all(k.startswith("r:") for k in final["booked"])


def test_two_equal_payments_are_never_merged_into_one() -> None:
    from datetime import date as d

    from custom_components.enable_banking.transactions import merge, normalize_all

    today = d(2026, 3, 12)
    # One read lists each movement once: a numbered coffee and an equal one
    # not numbered yet are two coffees.
    one_read = normalize_all([_row("7003", "2.10", "2026-03-11", "TARJETA CAFE NORTE"),
                              _row("0", "2.10", "2026-03-11", "TARJETA CAFE NORTE")], "EUR")
    stored = merge(None, one_read, today=today, keep_days=1100)
    assert len(stored["booked"]) == 2
    assert len(merge(stored, one_read, today=today, keep_days=1100)["booked"]) == 2
    # Once both are numbered there are still two.
    both = normalize_all([_row("7003", "2.10", "2026-03-11", "TARJETA CAFE NORTE"),
                          _row("7004", "2.10", "2026-03-11", "TARJETA CAFE NORTE")], "EUR")
    final = merge(stored, both, today=today, keep_days=1100)["booked"]
    assert sorted(final) == ["r:7003", "r:7004"]
    # Same day and amount but another shop: not the same movement.
    other = merge({"booked": {"r:7010": normalize_all([_row("7010", "5.00", "2026-03-11", "TARJETA FRUTERIA")], "EUR")[0]}},
                  normalize_all([_row("0", "5.00", "2026-03-11", "RECIBO GIMNASIO")], "EUR"), today=today, keep_days=1100)
    assert len(other["booked"]) == 2


def test_stored_repeats_are_left_once() -> None:
    """What older versions stored for a read with reference "0": r:0, r:0#1…"""
    from custom_components.enable_banking.transactions import normalize_all, reconcile

    good = normalize_all([_row("7001", "7.20", "2026-03-10", "TARJETA PANADERIA SOL"),
                          _row("7005", "40.00", "2026-03-11", "TRANSFERENCIA DE EMPRESA X 99887766554433 REF", "CRDT"),
                          _row("7007", "12.00", "2026-03-09", "TARJETA MERCADO")], "EUR")
    booked = {t["id"]: t for t in good}
    junk = normalize_all([_row("x", "40.00", "2026-03-11", "TRANSFERENCIA DE EMPRESA X 0001 99887766554433", "CRDT"),
                          _row("y", "7.20", "2026-03-10", "TARJETA PANADERIA SOL"),
                          _row("z", "80.00", "2026-03-08", "RECIBO LUZ")], "EUR")
    for position, tx in enumerate(junk):
        key = "r:0" if position == 0 else f"r:0#{position}"
        booked[key] = {**tx, "id": key}
    assert reconcile(booked, legacy_only=True) == 2
    # The two repeats went; the one with no twin stays, by its content.
    assert len(booked) == 4 and sum(1 for k in booked if k.startswith("h:")) == 1
    assert not any(k.startswith("r:0") for k in booked)
    assert reconcile(booked, legacy_only=True) == 0


async def test_repeats_stored_by_older_versions_go_at_start(hass: HomeAssistant, aioclient_mock, pem) -> None:
    _mock_api(aioclient_mock)
    result = await _run_flow(hass, pem)
    await hass.async_block_till_done()
    entry = result["result"]
    coordinator = entry.runtime_data
    stored = dict(coordinator._tx["accounts"]["hash-1"])
    twin = next(tx for tx in stored["booked"].values() if tx["id"] == "r:e1")
    stored["booked"] = {**stored["booked"], "r:0": {**twin, "id": "r:0"}}
    coordinator._tx = {**coordinator._tx, "accounts": {"hash-1": stored}, "history_done": ["hash-1"]}
    await coordinator._tx_store.async_save(coordinator._tx)
    assert len(coordinator.account_transactions("hash-1")) == 4

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    ids = [tx["id"] for tx in coordinator.account_transactions("hash-1") if tx["status"] == "BOOK"]
    assert len(ids) == 2 and "r:e1" in ids and "r:0" not in ids
