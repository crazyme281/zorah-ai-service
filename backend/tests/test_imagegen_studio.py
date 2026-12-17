"""Image studio: scene parsing, rendering, edits, engine, jobs and the /studio API."""
import base64
import io
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import config
from imagegen import edit, pngio, render
from imagegen.backends import Backend, BackendError, ShapesBackend
from imagegen.engine import GenRequest, ImageEngine, RequestError
from imagegen.scene import parse_prompt


# ---------------------------------------------------------------- scene parsing

def shapes(p):
    return [(o.shape, o.color_name, o.pos) for o in parse_prompt(p).objects]


def test_parse_colour_shape_background():
    s = parse_prompt("a red circle on a dark blue background")
    assert [(o.shape, o.color_name) for o in s.objects] == [("circle", "red")]
    assert s.background.kind == "solid" and s.background.stops[0] == tuple(int(c * 0.55) for c in (50, 100, 230))


def test_parse_counts_positions_sizes():
    assert [o.shape for o in parse_prompt("three small pink hexagons in a row").objects] == ["hexagon"] * 3
    assert all(o.size == 0.32 for o in parse_prompt("three small pink hexagons").objects)
    assert shapes("a blue square on the left and a red circle on the right") == [
        ("square", "blue", (0.25, 0.5)), ("circle", "red", (0.75, 0.5))]
    assert parse_prompt("a big green triangle top right").objects[0].pos == (0.75, 0.25)


def test_parse_reports_what_it_did_not_understand():
    s = parse_prompt("a cat riding a bicycle")
    assert s.mode == "abstract" and not s.objects
    assert s.ignored == ["cat", "riding", "bicycle"]
    assert any("vocabulary" in n for n in s.notes)


def test_parse_is_deterministic_and_tolerates_junk():
    assert parse_prompt("Gold STAR!!").to_dict() == parse_prompt("gold star").to_dict()
    for junk in ["", "   ", "🙂🙂", "a" * 5000, "red red red blue blue"]:
        parse_prompt(junk)                                   # must not raise


def test_parse_presets_and_gradients():
    assert parse_prompt("a star, sunset").background.name == "sunset"
    g = parse_prompt("a star on a gradient from red to blue").background
    assert g.kind == "gradient" and len(g.stops) == 2


# ---------------------------------------------------------------- rendering

def test_render_is_deterministic_and_seed_sensitive():
    s = parse_prompt("two stars and a circle")
    a, b = render.render_scene(s, 128, 128, 5), render.render_scene(s, 128, 128, 5)
    assert a.shape == (128, 128, 3) and a.dtype == np.uint8 and np.array_equal(a, b)
    assert not np.array_equal(a, render.render_scene(s, 128, 128, 6))


def test_circle_coverage_matches_pi_r_squared():
    # Anti-aliased coverage sums to the analytic area (no supersampling needed).
    yy, xx = np.mgrid[0:200, 0:200].astype(np.float32)
    d = render.sdf_for("circle", xx - 100, yy - 100, 60.0)
    area = np.clip(0.5 - d, 0, 1).sum()
    assert abs(area - np.pi * 60 ** 2) / (np.pi * 60 ** 2) < 0.005


def test_polygon_sdf_signs():
    v = render._polygon_vertices(6, 50.0)
    inside = render.sd_polygon(np.array([0.0]), np.array([0.0]), v)[0]
    outside = render.sd_polygon(np.array([90.0]), np.array([0.0]), v)[0]
    assert inside < 0 < outside


def test_shift_does_not_wrap():
    a = np.zeros((6, 6), dtype=np.float32); a[:, -1] = 1
    assert render._shift(a, 0, 2).sum() == 0                  # pushed off the edge, not wrapped to column 0
    assert render._shift(a, 2, 0)[2:, -1].sum() == 4


def test_layout_keeps_everything_inside_the_canvas_without_overlap():
    for prompt in ["a huge orange hexagon", "a big green triangle top right", "six small teal circles",
                   "moon and a small white star", "two gold stars and a blue square on the left"]:
        s = parse_prompt(prompt)
        geo = render._layout(s.objects, s.layout, 256, 256, np.random.default_rng(1), 0.0)
        for cx, cy, r in geo:
            assert r <= cx <= 256 - r + 1e-6 and r <= cy <= 256 - r + 1e-6, prompt
    s = parse_prompt("six small teal circles")
    geo = render._layout(s.objects, s.layout, 256, 256, np.random.default_rng(1), 0.0)
    for i in range(len(geo)):
        for j in range(i + 1, len(geo)):
            assert np.hypot(geo[i][0] - geo[j][0], geo[i][1] - geo[j][1]) >= geo[i][2] + geo[j][2]


def test_every_shape_renders():
    for name in ["circle", "square", "rectangle", "triangle", "star", "hexagon", "pentagon", "diamond",
                 "heart", "ring", "cross", "crescent"]:
        img = render.render_scene(parse_prompt(f"a gold {name} on a black background"), 96, 96, 0)
        assert (img.astype(int).sum(axis=2) > 100).sum() > 100, name   # something gold was drawn


def test_composite_objects_render_and_are_understood():
    from imagegen.scene import COMPOSITES
    for name in COMPOSITES:
        s = parse_prompt(f"create a picture of a {name}")
        assert [o.shape for o in s.objects] == [name] and s.ignored == [], name
        img = render.render_scene(s, 192, 192, 1)
        assert img.std() > 15, name                           # more than a flat fill
    assert [o.shape for o in parse_prompt("a house with a tree").objects] == ["house", "tree"]
    assert parse_prompt("a red car").objects[0].color_name == "red"
    # grounded things get a sky and a ground band; an explicit background is respected
    sky = render.render_scene(parse_prompt("a car"), 128, 128, 0)
    assert sky[2, 64, 2] > sky[2, 64, 0]                       # blue-ish sky at the top
    black = render.render_scene(parse_prompt("a car on a black background"), 128, 128, 0)
    assert black[2, 2].tolist() == [15, 15, 18]


def test_composites_fit_when_sharing_an_image():
    s = parse_prompt("a house with a tree")
    geo = render._layout(s.objects, s.layout, 256, 256, np.random.default_rng(0), 0.0)
    assert all(r >= 45 for _, _, r in geo)                    # not shrunk to specks
    for cx, cy, r in geo:
        assert r <= cx <= 256 - r and r <= cy <= 256 - r


# ---------------------------------------------------------------- edits

def _img(seed=0, n=64):
    return np.random.default_rng(seed).integers(0, 255, (n, n, 3), dtype=np.uint8)


def test_edit_validation():
    with pytest.raises(edit.EditError):
        edit.apply_ops(_img(), [])
    with pytest.raises(edit.EditError):
        edit.apply_ops(_img(), [{"op": "rm -rf"}])
    with pytest.raises(edit.EditError):
        edit.apply_ops(_img(), [{"op": "blur"}] * 9)
    with pytest.raises(edit.EditError):
        edit.apply_ops(_img(), [{"op": "blur", "amount": "x"}])
    # out-of-range strengths are clamped, not rejected
    assert edit.validate_ops([{"op": "blur", "amount": 99}])[0][1] == 1.0


def test_edit_filters_behave():
    x = _img()
    assert edit.apply_ops(x, [{"op": "brightness", "amount": 0}]).tolist() == x.tolist()
    g = edit.apply_ops(x, [{"op": "grayscale", "amount": 1}])
    assert np.array_equal(g[..., 0], g[..., 1]) and np.array_equal(g[..., 1], g[..., 2])
    assert edit.apply_ops(x, [{"op": "blur", "amount": 0.8}]).std() < x.std() * 0.6
    flat = np.full((32, 32, 3), 120, dtype=np.uint8)
    assert edit.apply_ops(flat, [{"op": "edges", "amount": 1}]).max() == 0       # no gradient, no edges
    step = np.zeros((32, 32, 3), dtype=np.uint8); step[:, 16:] = 255
    e = edit.apply_ops(step, [{"op": "edges", "amount": 1}])
    assert e[:, 15:17].min() > 200 and e[:, :10].max() == 0                      # edge found where it should be
    assert edit.apply_ops(flat, [{"op": "blur"}]).tolist() == flat.tolist()      # flat stays flat
    assert edit.apply_ops(x, [{"op": "pixelate", "amount": 0.5}]).shape == x.shape


def test_every_operation_runs_and_preserves_shape():
    x = _img(n=48)
    for name in edit.OPERATIONS:
        out = edit.apply_ops(x, [{"op": name}])
        assert out.shape == x.shape and out.dtype == np.uint8, name


# ---------------------------------------------------------------- engine

class _Boom(Backend):
    name, label = "boom", "Boom"

    def available(self): return True, ""
    def generate_one(self, *a, **k): raise BackendError("down")


def test_png_carries_provenance_metadata():
    img = ImageEngine([ShapesBackend()]).generate(GenRequest(prompt="a gold star", seed=42))[0]
    meta = pngio.read_metadata(img.png)
    assert meta["seed"] == "42" and meta["model"] == "shapes-1.0" and meta["prompt"] == "a gold star"


def test_variations_use_consecutive_seeds_and_reproduce():
    eng = ImageEngine([ShapesBackend()])
    a = eng.generate(GenRequest(prompt="a star", seed=100, n=3, width=128, height=128))
    assert [i.seed for i in a] == [100, 101, 102]
    b = eng.generate(GenRequest(prompt="a star", seed=101, width=128, height=128))[0]
    assert b.png == a[1].png                                  # seed 101 alone == 2nd variation


def test_auto_falls_back_but_explicit_does_not(monkeypatch):
    eng = ImageEngine([_Boom(), ShapesBackend()])
    monkeypatch.setattr(config, "IMAGEGEN_BACKEND_ORDER", "boom,shapes")
    assert eng.generate(GenRequest(prompt="a star", seed=1))[0].engine == "shapes"
    with pytest.raises(BackendError):
        eng.generate(GenRequest(prompt="a star", backend="boom"))


@pytest.mark.parametrize("kw", [
    {"prompt": ""}, {"prompt": "x" * 501}, {"prompt": "a", "width": 100}, {"prompt": "a", "width": 9999},
    {"prompt": "a", "width": 250}, {"prompt": "a", "n": 0}, {"prompt": "a", "n": 99},
    {"prompt": "a", "styles": ["nope"]}, {"prompt": "a", "seed": -1}, {"prompt": "a", "backend": "nope"},
])
def test_engine_rejects_bad_requests(kw):
    with pytest.raises(RequestError):
        ImageEngine([ShapesBackend()]).generate(GenRequest(**kw))


def test_strict_mode_refuses_instead_of_improvising():
    eng = ImageEngine([ShapesBackend()])
    with pytest.raises(BackendError) as e:
        eng.generate(GenRequest(prompt="draw a cat riding a bicycle", strict=True))
    msg = str(e.value)
    assert "cat" in msg and "car" in msg and "circle" in msg          # names what it can't do, and what it can
    assert eng.generate(GenRequest(prompt="draw a cat riding a bicycle"))[0].scene["mode"] == "abstract"  # default unchanged
    assert eng.generate(GenRequest(prompt="create a picture of a car", strict=True))[0].scene["understood"]


def test_unconfigured_engines_report_unavailable():
    infos = {i["id"]: i for i in ImageEngine().capabilities()["engines"]}
    assert infos["shapes"]["available"] and not infos["hosted"]["available"] and not infos["diffusion"]["available"]


# ---------------------------------------------------------------- HTTP API

@pytest.fixture()
def client(monkeypatch):
    import api
    users = {"pro": True, "free": False}
    cur = {"id": "pro"}
    api.app.dependency_overrides[api.require_user] = lambda: cur["id"]
    monkeypatch.setattr(api.subscriptions, "entitlements_for",
                        lambda uid: type("E", (), {"can_generate_images": users[uid.split(":")[0]]})())
    monkeypatch.setattr(api.subscriptions, "get_tier",
                        lambda uid: type("T", (), {"value": "PRO" if users[uid.split(":")[0]] else "FREE"})())
    c = TestClient(api.app)
    c.as_user = lambda u: cur.__setitem__("id", u)
    c.jobs = api.studio_router.jobs
    yield c
    api.app.dependency_overrides.pop(api.require_user, None)


def wait(c, job_id, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/studio/jobs/{job_id}").json()
        if j["status"] in ("done", "failed", "cancelled"):
            return j
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def data_url_to_arr(u):
    return pngio.decode_image(base64.b64decode(u.split(",", 1)[1]))


def test_requires_auth():
    import api
    api.app.dependency_overrides.pop(api.require_user, None)
    assert TestClient(api.app).post("/studio/generate", json={"prompt": "a star"}).status_code == 401


def test_capabilities_hide_internals(client):
    j = client.get("/studio/capabilities").json()
    assert j["allowed"] is True and j["tier"] == "PRO"
    assert [e["id"] for e in j["engines"]] == ["shapes"]
    assert set(j["engines"][0]) == {"id", "label", "reproducible"}      # no reasons, versions or vendors
    assert {"blur", "duotone"} <= {e["id"] for e in j["edits"]}
    client.as_user("free")
    assert client.get("/studio/capabilities").json()["allowed"] is False


def test_free_plan_cannot_generate_or_edit(client):
    client.as_user("free")
    assert client.post("/studio/generate", json={"prompt": "a star"}).status_code == 403
    assert client.post("/studio/edit", json={"image": "x", "ops": [{"op": "blur"}]}).status_code == 403


def test_generate_poll_and_decode(client):
    r = client.post("/studio/generate", json={"prompt": "a gold star on a black background", "seed": 7,
                                              "n": 2, "width": 256, "height": 256})
    assert r.status_code == 200
    j = wait(client, r.json()["job_id"])
    assert j["status"] == "done" and j["progress"] == {"done": 2, "total": 2}
    assert [x["seed"] for x in j["results"]] == [7, 8]
    first = j["results"][0]
    assert first["engine"] == "shapes" and first["reproducible"] is True
    assert {"kind": "shape", "value": "star", "color": "gold"} in first["scene"]["understood"]
    assert data_url_to_arr(first["image"]).shape == (256, 256, 3)


def test_same_seed_same_pixels_over_http(client):
    body = {"prompt": "a purple heart", "seed": 3, "width": 192, "height": 192}
    a = wait(client, client.post("/studio/generate", json=body).json()["job_id"])["results"][0]["image"]
    b = wait(client, client.post("/studio/generate", json=body).json()["job_id"])["results"][0]["image"]
    assert a == b


@pytest.mark.parametrize("body", [{"prompt": ""}, {"prompt": "a", "width": 100}, {"prompt": "a", "n": 50},
                                  {"prompt": "a", "styles": ["x"]}, {"prompt": "a", "engine": "hosted"}])
def test_bad_generate_requests_are_400(client, body):
    assert client.post("/studio/generate", json=body).status_code == 400


def test_jobs_are_private_to_their_owner(client):
    jid = client.post("/studio/generate", json={"prompt": "a star"}).json()["job_id"]
    wait(client, jid)
    client.as_user("pro:other")
    assert client.get(f"/studio/jobs/{jid}").status_code == 404
    assert client.delete(f"/studio/jobs/{jid}").json() == {"cancelled": False}


def test_daily_limit_and_refund_on_bad_request(client, monkeypatch):
    jobs = client.jobs
    monkeypatch.setattr(jobs, "daily_limit", 3)
    client.as_user("pro:limited")
    assert wait(client, client.post("/studio/generate", json={"prompt": "a star", "n": 3}).json()["job_id"])["status"] == "done"
    r = client.post("/studio/generate", json={"prompt": "a star"})
    assert r.status_code == 429 and "limit" in r.json()["detail"]
    client.as_user("pro:invalid")
    assert client.post("/studio/generate", json={"prompt": "", "n": 3}).status_code == 400
    assert jobs.daily.used("pro:invalid") == 0                       # a rejected request costs nothing


def test_concurrent_job_cap_and_cancel(client, monkeypatch):
    class Slow(Backend):
        name, label, version = "shapes", "Slow", "0"
        def available(self): return True, ""
        def generate_one(self, *a, **k):
            time.sleep(0.15)
            return np.zeros((128, 128, 3), np.uint8), None
    eng = ImageEngine([Slow()])
    monkeypatch.setattr(client.jobs, "engine", eng)
    monkeypatch.setattr(client.jobs, "max_active", 1)
    client.as_user("pro:busy")
    jid = client.post("/studio/generate", json={"prompt": "a star", "n": 4}).json()["job_id"]
    assert client.post("/studio/generate", json={"prompt": "a star"}).status_code == 429
    assert client.delete(f"/studio/jobs/{jid}").json() == {"cancelled": True}
    j = wait(client, jid)
    assert j["status"] == "cancelled" and len(j["results"]) < 4
    assert client.jobs.daily.used("pro:busy") == len(j["results"])   # unused images refunded


def test_strict_flag_over_http(client):
    jid = client.post("/studio/generate", json={"prompt": "draw a dragon", "strict": True}).json()["job_id"]
    j = wait(client, jid)
    assert j["status"] == "failed" and "dragon" in j["error"] and j["results"] == []
    ok = wait(client, client.post("/studio/generate", json={"prompt": "a picture of a car", "strict": True}).json()["job_id"])
    assert ok["status"] == "done" and ok["results"][0]["image"].startswith("data:image/png")


def jpeg_data_url(arr):
    buf = io.BytesIO(); Image.fromarray(arr).save(buf, "JPEG"); 
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def test_edit_endpoint(client):
    src = _img(n=80)
    r = client.post("/studio/edit", json={"image": jpeg_data_url(src), "ops": [{"op": "blur", "amount": 0.7}, {"op": "vignette"}]})
    assert r.status_code == 200
    out = data_url_to_arr(r.json()["image"])
    assert out.shape == src.shape and out.std() < src.std()
    p = client.post("/studio/edit", json={"image": jpeg_data_url(src), "ops": [{"op": "sepia"}], "format": "png"}).json()
    assert p["image"].startswith("data:image/png")


def test_edit_endpoint_rejects_bad_input(client, monkeypatch):
    src = jpeg_data_url(_img(n=40))
    assert client.post("/studio/edit", json={"image": src, "ops": [{"op": "nope"}]}).status_code == 400
    assert client.post("/studio/edit", json={"image": "data:image/png;base64,AAAA", "ops": [{"op": "blur"}]}).status_code == 400
    monkeypatch.setattr(config, "IMAGEGEN_EDIT_MAX_PIXELS", 100)
    assert client.post("/studio/edit", json={"image": src, "ops": [{"op": "blur"}]}).status_code == 413
