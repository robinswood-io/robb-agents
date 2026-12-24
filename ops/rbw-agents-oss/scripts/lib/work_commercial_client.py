"""Client Python souverain (stdlib uniquement) pour Work Commercial API v1."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

JsonDict = dict[str, object]
JsonList = list[JsonDict]


class WorkCommercialError(RuntimeError):
    """Erreur HTTP ou de contrat lors d'un appel à Work Commercial API v1."""

    def __init__(self, status: int, path: str, message: str) -> None:
        super().__init__(f"Work API {path} HTTP {status}: {message}")
        self.status = status
        self.path = path


def _as_dict(value: object) -> JsonDict:
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    raise WorkCommercialError(0, "decode", "Réponse JSON objet attendue")


def _as_dict_list(value: object) -> JsonList:
    if isinstance(value, list):
        return [_as_dict(item) for item in value if isinstance(item, dict)]
    raise WorkCommercialError(0, "decode", "Réponse JSON tableau attendue")


class WorkCommercialClient:
    """Client HTTP léger remplaçant les appels Sellsy v2 dans rbw-agents-oss."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        bearer_token: str | None = None,
        timeout_seconds: int = 15,
    ) -> None:
        raw_url = base_url or os.environ.get("RBW_WORK_API_BASE_URL") or "https://work.rbw.ovh/api/v1"
        self.base_url = raw_url.rstrip("/")
        self.api_key = (
            api_key
            if api_key is not None
            else (os.environ.get("WORK_API_KEY") or os.environ.get("RBW_WORK_API_KEY") or "")
        )
        self.bearer_token = (
            bearer_token if bearer_token is not None else os.environ.get("WORK_BEARER_TOKEN", "")
        )
        self.timeout_seconds = timeout_seconds

    def _headers(self, has_body: bool) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "rbw-agents-oss/2.1"}
        if has_body:
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        elif self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, object] | None = None,
        body: JsonDict | None = None,
    ) -> object:
        query = ""
        if params:
            clean = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
            if clean:
                query = "?" + urllib.parse.urlencode(clean)
        url = f"{self.base_url}{path}{query}"
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=payload,
            method=method,
            headers=self._headers(payload is not None),
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise WorkCommercialError(exc.code, path, detail) from exc
        except urllib.error.URLError as exc:
            raise WorkCommercialError(0, path, str(exc.reason)) from exc

    # --- Finance / Facturation / Recouvrement ---

    def get_invoicing_metrics(self) -> JsonDict:
        return _as_dict(self._request("GET", "/invoicing/metrics"))

    def list_invoices(
        self,
        status: str | None = None,
        q: str | None = None,
        limit: int = 120,
    ) -> JsonList:
        return _as_dict_list(
            self._request("GET", "/invoicing/invoices", params={"status": status, "q": q, "limit": limit})
        )

    def get_dunning_queue(self, status: str | None = None) -> JsonList:
        return _as_dict_list(self._request("GET", "/collections/dunning/queue", params={"status": status}))

    def scan_overdue_dunning(self) -> JsonDict:
        return _as_dict(self._request("POST", "/collections/dunning/scan", body={}))

    def escalate_rubypayeur(self, invoice_id: str) -> JsonDict:
        return _as_dict(self._request("POST", f"/collections/invoices/{invoice_id}/escalate-rubypayeur", body={}))

    def list_recovery_cases(self) -> JsonList:
        return _as_dict_list(self._request("GET", "/collections/recovery-cases"))

    def get_cutover_readiness(self) -> JsonDict:
        return _as_dict(self._request("GET", "/collections/cutover/readiness"))

    # --- GTM / Prospection / CRM & SIRENE ---

    def search_sirene(self, query: str, limit: int = 6) -> JsonList:
        return _as_dict_list(self._request("GET", "/crm/sirene/search", params={"q": query, "limit": limit}))

    def lookup_sirene(self, identifier: str) -> JsonDict:
        return _as_dict(self._request("GET", "/crm/sirene/lookup", params={"identifier": identifier}))

    def list_companies(
        self,
        q: str | None = None,
        status: str | None = None,
        segment: str | None = None,
        limit: int = 100,
    ) -> JsonDict:
        return _as_dict(
            self._request(
                "GET",
                "/crm/companies",
                params={"q": q, "status": status, "segment": segment, "limit": limit},
            )
        )

    def create_or_find_company(
        self,
        name: str,
        siren: str | None = None,
        siret: str | None = None,
        vat_number: str | None = None,
        email: str | None = None,
        segment: str = "pme",
        notes: str | None = None,
        billing_address: dict[str, str] | None = None,
    ) -> tuple[JsonDict, bool]:
        lookup_term = siren or name
        found = self.list_companies(q=lookup_term, limit=25)
        raw_items = found.get("items", [])
        items = raw_items if isinstance(raw_items, list) else []
        norm_name = name.strip().lower()
        for raw_comp in items:
            if not isinstance(raw_comp, dict):
                continue
            if siren and raw_comp.get("siren") == siren:
                return _as_dict(raw_comp), False
            if str(raw_comp.get("name", "")).strip().lower() == norm_name:
                return _as_dict(raw_comp), False

        body: JsonDict = {"name": name.strip(), "segment": segment, "status": "prospect"}
        if siren:
            body["siren"] = siren
        if siret:
            body["siret"] = siret
        if vat_number:
            body["vatNumber"] = vat_number
        if email:
            body["email"] = email
        if notes:
            body["notes"] = notes
        if billing_address:
            body["billingAddress"] = billing_address
        return _as_dict(self._request("POST", "/crm/companies", body=body)), True

    def create_contact(
        self,
        company_id: str,
        first_name: str,
        last_name: str,
        email: str | None = None,
        salutation: str | None = None,
        position: str | None = None,
        is_billing: bool = False,
    ) -> JsonDict:
        body: JsonDict = {
            "firstName": first_name,
            "lastName": last_name,
            "isBillingContact": is_billing,
        }
        if email:
            body["email"] = email
        if salutation in ("M.", "Mme"):
            body["salutation"] = salutation
        if position:
            body["position"] = position
        return _as_dict(self._request("POST", f"/crm/companies/{company_id}/contacts", body=body))

    def get_pipeline(self) -> JsonList:
        return _as_dict_list(self._request("GET", "/crm/opportunities/pipeline"))

    def create_opportunity(
        self,
        company_id: str,
        title: str,
        expected_amount_ht_cents: int = 0,
        stage: str = "qualification",
        source: str | None = None,
    ) -> JsonDict:
        body: JsonDict = {
            "companyId": company_id,
            "title": title,
            "expectedAmountHtCents": max(0, int(expected_amount_ht_cents)),
            "stage": stage,
        }
        if source:
            body["source"] = source
        return _as_dict(self._request("POST", "/crm/opportunities", body=body))

    def create_activity(
        self,
        company_id: str,
        body_text: str,
        kind: str = "note",
        opportunity_id: str | None = None,
    ) -> JsonDict:
        body: JsonDict = {"companyId": company_id, "body": body_text, "kind": kind}
        if opportunity_id:
            body["opportunityId"] = opportunity_id
        return _as_dict(self._request("POST", "/crm/activities", body=body))
