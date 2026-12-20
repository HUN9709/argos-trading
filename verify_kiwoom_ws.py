"""Optional real WebSocket framing check against a local synthetic exchange only."""
import json
from threading import Event, Thread
import unittest

from kiwoom_fixture import Fixture
from kiwoom_orders import Trial, _proposal, _result, example


class LoopbackSocketTest(unittest.TestCase):
    def test_login_registration_and_duplicate_order_fills(self):
        from websockets.sync.client import connect
        from websockets.sync.server import serve

        fixture = self.enterContext(Fixture().running())
        trial = Trial(fixture, _proposal(example()), _result("normal"))
        self.addCleanup(lambda: trial.ledger.close())
        local_handler = fixture.realtime
        committed = Event()

        def exchange(ws):
            if ws.request.path != "/api/websocket" or ws.request.headers.get("X-Argos-Fixture") != fixture.nonce:
                return
            for _ in range(2):
                request = json.loads(ws.recv(timeout=3))
                reply = local_handler(request)
                ws.send(json.dumps(reply))
            if committed.wait(3):
                for frame in list(fixture.notices):
                    ws.send(json.dumps(frame))

        with serve(exchange, "127.0.0.1", 0, compression=None, close_timeout=1) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.socket.getsockname()[1]
                with connect(f"ws://127.0.0.1:{port}/api/websocket", proxy=None,
                             additional_headers={"X-Argos-Fixture": fixture.nonce},
                             compression=None, open_timeout=3, close_timeout=1) as ws:
                    def register(message):
                        ws.send(json.dumps(message))
                        return json.loads(ws.recv(timeout=3))

                    fixture.realtime = register
                    trial.issue("submit")
                    fixture.fill(duplicate=True)
                    committed.set()
                    received = [json.loads(ws.recv(timeout=3)) for _ in range(3)]
                    self.assertEqual(received, fixture.notices)
                    fixture.notices[:] = received
                    fixture.realtime = local_handler
            finally:
                server.shutdown()
                thread.join(3)
        trial.receive()
        trial.restart()
        trial.reconcile()
        self.assertTrue(trial.out["reconciled"])
        self.assertEqual((trial.out["notifications"], trial.out["duplicates"]), (3, 1))
        self.assertEqual(trial.out["filled"], 1)
        self.assertEqual(trial.ledger.snapshot()["reserved"], 826125)


if __name__ == "__main__":
    unittest.main()
