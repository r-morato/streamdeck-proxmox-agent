"""Offline tests: no Stream Deck or Proxmox needed.

    pip install -r requirements-dev.txt
    pytest
"""
import pytest

import agent as A

GIB, TIB = 1024**3, 1024**4

HOST = {"memory": {"used": 1024**3, "total": 4 * 1024**3}, "rootfs": {"used": 1, "total": 4},
        "cpu": 0.1, "uptime": 3600, "loadavg": ["0.10", "0.20", "0.30"]}


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(A.time, "time", c)
    return c


@pytest.fixture
def tiles(monkeypatch):
    """Capture tiles as (title, value, subtitle) instead of drawing images."""
    monkeypatch.setattr(A, "render_tile",
                        lambda size, title, value, subtitle="", bg=None: (title, value, subtitle))

    def render(page, state):
        return page.tiles(state, (72, 72), A.make_pct_color({}))
    return render


class FakeProxmox:
    """Stands in for ProxmoxClient: answers from dicts, or fails like _get does."""

    def __init__(self):
        self.up = {"status": True, "lxc": True, "qemu": True, "storage": True}
        self.lxc = [{"vmid": 101, "name": "pihole", "status": "running", "cpu": 0.05, "netin": 0, "netout": 0}]
        self.qemu = [{"vmid": 200, "name": "win11", "status": "stopped", "netin": 0, "netout": 0}]
        # shaped like GET /nodes/{node}/storage
        self.pools = [
            {"storage": "local", "type": "dir", "enabled": 1, "active": 1,
             "total": 100 * GIB, "used": 40 * GIB, "avail": 60 * GIB},
            {"storage": "tank", "type": "zfspool", "enabled": 1, "active": 1,
             "total": 4 * TIB, "used": int(3.7 * TIB), "avail": int(0.3 * TIB)},
            {"storage": "nas-backups", "type": "nfs", "enabled": 1, "active": 0},
            {"storage": "old-usb", "type": "dir", "enabled": 0, "active": 0},
        ]

    def node_status(self):
        return HOST if self.up["status"] else None

    def _get(self, path):
        kind = path.rsplit("/", 1)[-1]
        if not self.up[kind]:
            return None
        return [dict(g) for g in getattr(self, {"storage": "pools"}.get(kind, kind))]

    guests = A.ProxmoxClient.guests  # the real all-or-nothing logic
    storage = A.ProxmoxClient.storage
    node = "pve"


def state(refresh=5):
    return A.State({"refresh_seconds": refresh})


# --- guest list ---------------------------------------------------------------

def test_guests_lists_both_kinds_sorted():
    px = FakeProxmox()
    assert [(g["vmid"], g["kind"]) for g in px.guests()] == [(101, "LXC"), (200, "VM")]


@pytest.mark.parametrize("down", ["lxc", "qemu"])
def test_partial_guest_list_is_not_published(down):
    px = FakeProxmox()
    px.up[down] = False
    assert px.guests() is None


def test_failed_poll_keeps_last_guests_then_goes_stale(clock, tiles):
    st, px = state(), FakeProxmox()
    st.update_host_and_guests(px)
    assert [t[1] for t in tiles(A.GuestsPage(0), st)] == ["pihole", "win11"]

    px.up["lxc"] = False  # containers endpoint starts failing
    clock.now += 10
    st.update_host_and_guests(px)
    assert [t[1] for t in tiles(A.GuestsPage(0), st)] == ["pihole", "win11"]  # one blip: keep showing

    clock.now += 600
    st.update_host_and_guests(px)
    assert tiles(A.GuestsPage(0), st) == [("GUESTS", "no data", "10m ago")]

    px.up["lxc"] = True
    st.update_host_and_guests(px)
    assert [t[1] for t in tiles(A.GuestsPage(0), st)] == ["pihole", "win11"]


def test_node_without_guests_says_so(clock, tiles):
    st, px = state(), FakeProxmox()
    px.lxc, px.qemu = [], []
    st.update_host_and_guests(px)
    assert tiles(A.GuestsPage(0), st) == [("GUESTS", "none", "on this node")]


def test_before_first_poll_pages_say_no_data(clock, tiles):
    st = state()
    assert tiles(A.HostPage(), st) == [("HOST", "no data", "")]
    assert tiles(A.GuestsPage(0), st) == [("GUESTS", "no data", "")]
    assert tiles(A.NetworkPage(), st) == [("NETWORK", "no data", "")]


# --- host page ----------------------------------------------------------------

def test_host_page_shows_stats_then_no_data_when_api_stops(clock, tiles):
    st, px = state(), FakeProxmox()
    st.update_host_and_guests(px)
    shown = tiles(A.HostPage(), st)
    assert shown[0] == ("CPU", "10%", "")
    assert shown[1][:2] == ("RAM", "25%")

    px.up = {k: False for k in px.up}
    clock.now += 600
    st.update_host_and_guests(px)
    assert tiles(A.HostPage(), st) == [("HOST", "no data", "10m ago")]


def test_stale_threshold_follows_refresh_seconds(clock):
    st = state(refresh=20)  # 3 x 20s = 60s
    assert A.stale_age(st, clock.now - 59) is None
    assert A.stale_age(st, clock.now - 61) == pytest.approx(61)
    assert A.stale_age(state(refresh=1), clock.now - 29) is None  # never under 30s


# --- network page -------------------------------------------------------------

def test_network_rates_and_stale_counters(clock, tiles):
    st, px = state(), FakeProxmox()
    st.update_host_and_guests(px)
    px.lxc[0].update(netin=10 * 1024**2, netout=1024**2)  # pihole moved 11 MiB in 10s
    clock.now += 10
    st.update_host_and_guests(px)
    shown = tiles(A.NetworkPage(), st)
    assert shown[0][0] == "TOTAL IN" and shown[2][:2] == ("TOP TALKER", "pihole")
    assert st.net_rate["in_bps"] == pytest.approx(1024**2)

    px.up["qemu"] = False
    clock.now += 600
    st.update_host_and_guests(px)
    assert tiles(A.NetworkPage(), st) == [("NETWORK", "no data", "10m ago")]


def test_counters_survive_a_failed_poll(clock):
    st, px = state(), FakeProxmox()
    st.update_host_and_guests(px)
    px.up["lxc"] = False
    clock.now += 5
    st.update_host_and_guests(px)
    px.up["lxc"] = True
    px.lxc[0].update(netin=1000)
    clock.now += 5
    st.update_host_and_guests(px)
    # 1000 bytes over the full 10s since the last good poll, not a bogus spike
    assert st.net_rate["in_bps"] == pytest.approx(100)


# --- layout -------------------------------------------------------------------

def test_guest_pages_follow_guest_count(clock):
    agent = A.Agent.__new__(A.Agent)  # skip __init__: it opens the Stream Deck
    agent.cfg = {"health_checks": [], "enable_speedtest": False}
    agent.state = state()
    agent.state.guests = [{"vmid": i} for i in range(13)]
    names = [p.name for p in agent.compute_pages(page_size=6)]
    assert names == ["Host", "Storage", "Guests", "Guests", "Guests", "Network", "Health"]
    agent.cfg["enable_storage"] = False
    assert "Storage" not in [p.name for p in agent.compute_pages(page_size=6)]


# --- storage page ---------------------------------------------------------------

def test_storage_offline_first_then_fullest(clock, tiles):
    st, px = state(), FakeProxmox()
    st.update_storage(px)
    assert tiles(A.StoragePage(0), st) == [
        ("nas-backups", "DOWN", "offline"),  # a share that dropped off is the loudest tile
        ("tank", "92%", "307G free"),
        ("local", "40%", "60.0G free"),
    ]  # disabled pools are left out


def test_storage_tile_colours_follow_thresholds(clock, monkeypatch):
    seen = []
    monkeypatch.setattr(A, "render_tile", lambda size, title, value, subtitle="", bg=None: seen.append((title, bg)))
    st, px = state(), FakeProxmox()
    st.update_storage(px)
    A.StoragePage(0).tiles(st, (72, 72), A.make_pct_color({"warn": 75, "bad": 90}))
    assert dict(seen) == {"nas-backups": A.COLOR_BAD, "tank": A.COLOR_BAD, "local": A.COLOR_OK}


def test_storage_pools_option_limits_the_page(clock, tiles):
    st, px = A.State({"refresh_seconds": 5, "storage_pools": ["local"]}), FakeProxmox()
    st.update_storage(px)
    assert [t[0] for t in tiles(A.StoragePage(0), st)] == ["local"]


def test_storage_keeps_last_good_list_then_goes_stale(clock, tiles):
    st, px = state(), FakeProxmox()
    assert tiles(A.StoragePage(0), st) == [("STORAGE", "no data", "")]
    st.update_storage(px)
    px.up["storage"] = False
    clock.now += 10
    st.update_storage(px)
    assert len(tiles(A.StoragePage(0), st)) == 3
    clock.now += 600
    st.update_storage(px)
    assert tiles(A.StoragePage(0), st) == [("STORAGE", "no data", "10m ago")]


def test_storage_with_nothing_to_show(clock, tiles):
    st, px = state(), FakeProxmox()
    px.pools = [{"storage": "cephfs", "enabled": 1, "active": 1, "total": 0}]
    st.update_storage(px)
    assert tiles(A.StoragePage(0), st) == [("STORAGE", "none", "no pools to show")]


def test_storage_pages_follow_pool_count(clock):
    agent = A.Agent.__new__(A.Agent)
    agent.cfg = {"health_checks": [], "enable_speedtest": False}
    agent.state = state()
    agent.state.storage = [{"name": str(i)} for i in range(7)]
    assert [p.name for p in agent.compute_pages(page_size=6)].count("Storage") == 2


@pytest.mark.parametrize("n,want", [(0, "0B"), (512, "512B"), (1536, "1.5K"), (60 * GIB, "60.0G"),
                                    (int(0.3 * TIB), "307G"), (3 * TIB, "3.0T")])
def test_human_bytes(n, want):
    assert A.human_bytes(n) == want


def test_in_window_wraps_midnight():
    assert A.in_window("23:00", "23:00", "06:00")
    assert A.in_window("02:30", "23:00", "06:00")
    assert not A.in_window("06:00", "23:00", "06:00")
    assert not A.in_window("12:00", "23:00", "06:00")
    assert A.in_window("12:00", "08:00", "18:00")
    assert not A.in_window("18:00", "08:00", "18:00")
    assert not A.in_window("12:00", "12:00", "12:00")  # empty window


class FakeDeck:
    def __init__(self):
        self.brightness = None

    def set_brightness(self, b):
        self.brightness = b


@pytest.mark.parametrize("hhmm, idle_for, want", [
    ("12:00", 10_000, 75),  # day, idle_dim_seconds 0: always on
    ("23:30", 10, 75),      # night, just pressed a key
    ("23:30", 301, 0),      # night, idle past wake_seconds
    ("05:59", 301, 0),
    ("06:00", 301, 75),     # window ended
])
def test_night_window_brightness(clock, monkeypatch, hhmm, idle_for, want):
    monkeypatch.setattr(A.time, "strftime", lambda fmt: hhmm)
    agent = A.Agent.__new__(A.Agent)  # skip __init__: no Proxmox or deck needed
    agent.cfg = {"brightness": 75, "idle_dim_seconds": 0,
                 "night": {"start": "23:00", "end": "06:00", "brightness": 0, "wake_seconds": 300}}
    agent.last_activity = clock.now - idle_for
    agent._applied_brightness = None
    deck = FakeDeck()
    agent.apply_idle_brightness(deck)
    assert deck.brightness == want
