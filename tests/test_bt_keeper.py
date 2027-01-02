"""BluetoothKeeper: reconnects a dropped speaker."""

from app.audio.bt_keeper import BluetoothKeeper

BT = {"bluetooth": True, "name": "SC-NA30", "address": "AA"}
BUILTIN = {"bluetooth": False, "name": "Built-in Audio Stereo"}


def make(outputs, speakers, connects_ok):
    state = {"out": outputs}
    tried = []

    def current():
        return state["out"]

    def connect(mac):
        tried.append(mac)
        if mac in connects_ok:
            state["out"] = {"bluetooth": True, "name": "spk", "address": mac}

    keeper = BluetoothKeeper(current_output=current, speakers=lambda: list(speakers),
                             connect=connect, settle_s=0)
    return keeper, tried, state


def test_connected_speaker_is_left_alone_and_remembered():
    keeper, tried, _ = make(BT, ["AA", "BB"], [])
    assert keeper.check_once()
    assert tried == [] and keeper.last_address == "AA"


def test_dropped_speaker_is_reconnected_last_one_first():
    keeper, tried, state = make(BT, ["BB", "AA"], ["AA", "BB"])
    keeper.check_once()
    state["out"] = BUILTIN
    assert keeper.check_once()
    assert tried == ["AA"]


def test_tries_the_others_when_the_last_one_is_gone():
    keeper, tried, _ = make(BUILTIN, ["AA", "BB"], ["BB"])
    keeper.last_address = "AA"
    assert keeper.check_once()
    assert tried == ["AA", "BB"]


def test_nothing_to_connect():
    keeper, tried, _ = make(BUILTIN, ["AA"], [])
    assert not keeper.check_once()
    assert tried == ["AA"]
