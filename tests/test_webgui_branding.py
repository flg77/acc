"""The shared corporate logo -- kept by the server, set by an operator.

Pinned here:

* only a PNG / JPEG / SVG / WebP data URL up to 512 KB is accepted;
* on a cluster (OpenShift) the logo is key ``logo`` of the named ConfigMap,
  read with one GET and written with one merge PATCH (null removes it), and a
  refusal says what to grant;
* on a standalone host it is a file in the branding directory;
* with neither, the read says why and a write is 409;
* a viewer reads, only an operator writes.
"""

from __future__ import annotations

import base64
import io
import json
import urllib.error

import pytest

pytest.importorskip("fastapi")

from acc.webgui import routes_branding as rb  # noqa: E402

PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()


@pytest.fixture(autouse=True)
def _fresh_environment(monkeypatch):
    import acc.deploy as deploy

    for var in ("ACC_ENVIRONMENT", "ACC_DEPLOY_MODE", "ACC_CORPUS_NAME", "KUBERNETES_SERVICE_HOST",
                rb.CONFIGMAP_VAR, rb.DIR_VAR):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ACC_ENVIRONMENT", "standalone")
    monkeypatch.setattr(deploy, "_cached", None)
    yield
    deploy._cached = None


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    sa = tmp_path / "sa"
    sa.mkdir()
    (sa / "token").write_text("sa-token", encoding="utf-8")
    (sa / "namespace").write_text("wksp-user2", encoding="utf-8")
    monkeypatch.setenv("ACC_ENVIRONMENT", "cluster")
    monkeypatch.setenv("ACC_SERVICEACCOUNT_DIR", str(sa))
    monkeypatch.setenv("ACC_KUBERNETES_API", "http://k8s.test")
    sent: list = []

    def answer(code, data=None):
        def urlopen(request, timeout=None, context=None):
            sent.append(request)
            if code != 200:
                raise urllib.error.HTTPError(request.full_url, code, "x", {}, io.BytesIO(b""))
            return _Response(json.dumps({"data": data or {}}).encode())
        monkeypatch.setattr("urllib.request.urlopen", urlopen)

    answer(200)
    return sent, answer


class TestTheImage:
    @pytest.mark.parametrize("logo", [
        None, 42, "https://example.com/logo.png", "data:text/html;base64,PGI+",
        "data:image/png;base64,not base64!", "data:image/gif;base64,R0lGOD",
    ])
    def test_anything_but_an_image_data_url_is_refused(self, logo):
        with pytest.raises(rb.BrandingError):
            rb.check(logo)

    def test_an_image_over_512_kb_is_refused(self):
        big = "data:image/png;base64," + base64.b64encode(b"x" * (rb.MAX_BYTES + 1)).decode()
        with pytest.raises(rb.BrandingError, match="limit is 512 KB"):
            rb.check(big)

    @pytest.mark.parametrize("mime", ["png", "jpeg", "svg+xml", "webp"])
    def test_the_four_formats_pass(self, mime):
        logo = f"data:image/{mime};base64," + base64.b64encode(b"img").decode()
        assert rb.check(logo) == logo


class TestTheDirectory:
    def test_written_read_and_removed(self, tmp_path, monkeypatch):
        monkeypatch.setenv(rb.DIR_VAR, str(tmp_path))
        assert rb.read() is None
        rb.write(PNG)
        assert rb.read() == PNG
        assert [p.name for p in tmp_path.iterdir()] == ["logo"]
        rb.write(None)
        assert rb.read() is None

    def test_nothing_configured_says_why_and_refuses_a_write(self):
        kind, _, reason = rb._store()
        assert kind == "" and rb.DIR_VAR in reason
        with pytest.raises(rb.BrandingError) as info:
            rb.write(PNG)
        assert info.value.status == 409


class TestTheConfigMap:
    def test_a_cluster_without_one_names_the_variable(self, cluster):
        kind, _, reason = rb._store()
        assert kind == "" and rb.CONFIGMAP_VAR in reason and "operator" in reason

    def test_read_is_one_get_of_the_named_configmap(self, cluster, monkeypatch):
        sent, answer = cluster
        answer(200, {"logo": PNG})
        monkeypatch.setenv(rb.CONFIGMAP_VAR, "acc-webgui-branding")
        assert rb.read() == PNG
        (request,) = sent
        assert request.get_method() == "GET"
        assert request.full_url == "http://k8s.test/api/v1/namespaces/wksp-user2/configmaps/acc-webgui-branding"

    def test_write_is_one_merge_patch_and_null_removes(self, cluster, monkeypatch):
        sent, _ = cluster
        monkeypatch.setenv(rb.CONFIGMAP_VAR, "acc-webgui-branding")
        rb.write(PNG)
        rb.write(None)
        set_, remove = sent
        assert set_.get_method() == "PATCH"
        assert set_.get_header("Content-type") == "application/merge-patch+json"
        assert json.loads(set_.data) == {"data": {"logo": PNG}}
        assert json.loads(remove.data) == {"data": {"logo": None}}

    @pytest.mark.parametrize("code,status,words", [
        (403, 403, "the ACC operator grants that"), (404, 409, "operator creates it"),
        (500, 502, "HTTP 500"),
    ])
    def test_a_refusal_says_what_to_fix(self, cluster, monkeypatch, code, status, words):
        _, answer = cluster
        answer(code)
        monkeypatch.setenv(rb.CONFIGMAP_VAR, "acc-webgui-branding")
        with pytest.raises(rb.BrandingError) as info:
            rb.write(PNG)
        assert info.value.status == status and words in str(info.value)


class TestTheRoute:
    def _client(self, tier="operator"):
        from fastapi import FastAPI, HTTPException
        from fastapi.testclient import TestClient

        from acc.webgui.auth import Principal, require_operator, require_viewer

        app = FastAPI()
        app.include_router(rb.router)
        who = Principal(user="alice", role=tier)
        app.dependency_overrides[require_viewer] = lambda: who
        if tier == "operator":
            app.dependency_overrides[require_operator] = lambda: who
        else:
            def refuse():
                raise HTTPException(status_code=403, detail="operator role required")
            app.dependency_overrides[require_operator] = refuse
        return TestClient(app)

    def test_an_operator_sets_and_everyone_reads(self, tmp_path, monkeypatch):
        monkeypatch.setenv(rb.DIR_VAR, str(tmp_path))
        assert self._client().put("/api/branding/logo", json={"logo": PNG}).status_code == 200
        body = self._client(tier="viewer").get("/api/branding").json()
        assert body["logo"] == PNG and body["stored"] is True
        assert self._client().delete("/api/branding/logo").status_code == 200
        assert self._client(tier="viewer").get("/api/branding").json()["logo"] is None

    def test_a_viewer_cannot_write(self, tmp_path, monkeypatch):
        monkeypatch.setenv(rb.DIR_VAR, str(tmp_path))
        assert self._client(tier="viewer").put("/api/branding/logo", json={"logo": PNG}).status_code == 403
        assert self._client(tier="viewer").delete("/api/branding/logo").status_code == 403

    def test_a_bad_image_is_400(self, tmp_path, monkeypatch):
        monkeypatch.setenv(rb.DIR_VAR, str(tmp_path))
        resp = self._client().put("/api/branding/logo", json={"logo": "data:text/plain;base64,aGk="})
        assert resp.status_code == 400

    def test_no_store_reads_as_not_stored_with_the_reason(self):
        body = self._client().get("/api/branding").json()
        assert body == {"logo": None, "stored": False, "where": "", "reason": body["reason"]}
        assert rb.DIR_VAR in body["reason"]

    def test_an_unreadable_configmap_still_answers(self, cluster, monkeypatch):
        _, answer = cluster
        answer(403)
        monkeypatch.setenv(rb.CONFIGMAP_VAR, "acc-webgui-branding")
        body = self._client().get("/api/branding").json()
        assert body["logo"] is None and body["stored"] is True and "may not read" in body["reason"]
