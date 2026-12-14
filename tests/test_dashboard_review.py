import json
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from dashboard.server import Handler, Reader
from scheduler.node_contracts import NodeResult
from tests.test_lifecycle_stage4 import setup


@pytest.mark.parametrize("action,expected", [("approve", "DONE"), ("reject", "ESCALATED")])
def test_review_from_local_console(tmp_path, action, expected):
    executor, _ = setup(tmp_path, replace_handler=lambda original:
                        lambda ctx: NodeResult("wait_input", "review this node", wait_reason="human"))
    assert executor.run("report").status == "AWAITING_INPUT"
    run = Reader(tmp_path).board()["tasks"][0]["runs"][0]
    data = dict(run_id=run["id"], wait_id=run["wait"]["id"], action=action, note="checked")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.workspace = tmp_path
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        def post(source):
            request = Request(origin + "/api/review", data=json.dumps(data).encode(),
                              headers={"Content-Type": "application/json", "Origin": source})
            with urlopen(request) as response:
                return json.load(response)
        try:
            with pytest.raises(HTTPError) as forbidden:
                post("https://other.invalid")
            assert forbidden.value.code == 403
            assert post(origin)["status"] == expected
            with pytest.raises(HTTPError) as stale:
                post(origin)
            assert stale.value.code == 409
        finally:
            server.shutdown()
            thread.join()
    updated = Reader(tmp_path).board()["tasks"][0]["runs"][0]
    assert updated["wait"] is None
    assert updated["reviews"][-1]["note"] == "checked"
