"""Official mock REST protocol with fake transport. No Windows keys, network or real ledger."""
from collections import deque
import json
from threading import Lock
import unittest
from unittest.mock import patch

import kiwoom_mock54 as wire


class Session:
    def __init__(self, key, secret):
        self._rest, self._next = Lock(), {}
        self._app_secret = secret
        self._token = "SIMULATED"
        self.auth = self.connects = 0
        self.calls = []

    def authenticate(self):
        self.connects += 1

    def _authorize(self):
        self.auth += 1

    def _pace(self, tr):
        self.calls.append(tr)


class Response:
    def __init__(self, data, headers=None, status=200):
        self.status = status
        self.body = data if isinstance(data, bytes) else json.dumps(dict(return_code=0, **data)).encode()
        self.headers = headers or {}

    def getheader(self, key, default=None):
        return self.headers.get(key, default)

    def read(self, size):
        return self.body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class Connection:
    def __init__(self, suite):
        self.suite = suite

    def set_debuglevel(self, level):
        self.suite.assertEqual(level, 0)

    def connect(self):
        self.suite.trace.append("tls")

    def request(self, method, path, body, headers):
        self.suite.trace.append("post")
        self.suite.requests.append((method, path, json.loads(body), headers))

    def getresponse(self):
        reply = self.suite.replies.popleft()
        if isinstance(reply, Exception):
            raise reply
        return reply

    def close(self):
        self.suite.trace.append("close")


ACCOUNT = "00001234"
SYMBOL = "005930"
QUOTE = dict(stk_cd=SYMBOL, cur_prc="-178000", upl_pric="+209000", lst_pric="-113000")
FUNDS = dict(entr="00010000000", d2_entra="000009821950", ord_alow_amt="000009821950")
HELD = dict(stk_cd="A005930", rmnd_qty="00001", trde_able_qty="00001")
HISTORY = dict(stk_cd="A005930", ord_no="0000101", orig_ord_no="0000000", trde_tp="지정가",
               io_tp_nm="현금매수", ord_qty="0001", ord_uv="000178100", cntr_uv="000178000",
               cntr_qty="00001", cntr_no="0000009", mdfy_cncl_tp="", dmst_stex_tp="KRX")
COST = dict(stk_cd=SYMBOL, ord_no="0000101", cntr_qty="1", cntr_pric="178000",
            tdy_trde_cmsn="50", tdy_trde_tax="0", stex_tp="1")
PENDING = dict(stk_cd=SYMBOL, acnt_no=ACCOUNT, ord_no="0000102", orig_ord_no="0000000",
               io_tp_nm="+매수", ord_qty="1", ord_pric="159000", oso_qty="1", stex_tp="1")


class MockWireTests(unittest.TestCase):
    def setUp(self):
        self.replies, self.requests, self.trace = deque(), [], []
        self.enterContext(patch.object(wire, "_client_class", return_value=Session))
        self.enterContext(patch.object(wire, "sleep"))
        self.enterContext(patch.object(wire, "HTTPSConnection", side_effect=self.open))
        self.api = wire.KiwoomMock54("synthetic-key", "synthetic-secret")

    def open(self, host, *, context, timeout):
        self.assertEqual(host, "mockapi.kiwoom.com")
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, wire.ssl.CERT_REQUIRED)
        self.assertLessEqual(timeout, 5)
        return Connection(self)

    def account(self):
        self.replies.append(Response(dict(acctNo=ACCOUNT)))
        alias = self.api.account()
        self.assertRegex(alias, "^[0-9a-f]{64}$")
        self.trace.clear()
        self.requests.clear()
        return alias

    def send(self, op="submit", price=178100, **changes):
        args = dict(operation=op, side="buy", symbol=SYMBOL, qty=1, price=price,
                    allowed=lambda: self.trace.append("gate") is None)
        return self.api.send(**dict(args, **changes))

    def test_reuse_client_and_read_quote_no_new_token(self):
        client = Session("test", "secret")
        api = wire.KiwoomMock54.from_client(client)
        api.connect()
        self.replies.append(Response(QUOTE))
        self.assertEqual(api.quote(), dict(price=178000, upper=209000, lower=113000))
        self.assertEqual((client.connects, client.auth, client.calls), (1, 1, ["ka10001"]))
        method, path, body, headers = self.requests[0]
        self.assertEqual((method, path, body), ("POST", "/api/dostk/stkinfo", dict(stk_cd=SYMBOL)))
        self.assertEqual(headers["authorization"], "Bearer SIMULATED")
        with self.assertRaises(wire.MockError):
            wire.KiwoomMock54.from_client(object())

    def test_read_only_snapshot_joins_fills_d2_and_fees(self):
        self.replies.extend(map(Response, (
            dict(acctNo=ACCOUNT), dict(acnt_ord_cntr_prst_array=[HISTORY]), dict(oso=[PENDING]),
            dict(cntr=[COST]), dict(acnt_evlt_remn_indv_tot=[HELD]), FUNDS)))
        snapshot = self.api.query()
        self.assertNotIn(ACCOUNT, repr(snapshot))
        self.assertEqual((snapshot["cash"], snapshot["available"]), (9821950, 9821950))
        self.assertEqual((snapshot["held"], snapshot["sellable"]), (1, 1))
        self.assertEqual(snapshot["pending"][0]["remaining"], 1)
        item, = snapshot["history"]
        self.assertEqual((item["order"], item["units"], item["execution"], item["fill"], item["fee"],
                          item["tax"]), ("0000101", 1, 178000, "0000009", 50, 0))
        self.assertEqual([r[3]["api-id"] for r in self.requests],
                         ["ka00001", "kt00009", "ka10075", "ka10076", "kt00018", "kt00001"])
        for _, path, _, _ in self.requests:
            self.assertEqual(path, "/api/dostk/acnt")

    def test_manual_balance_reads_only_three_queries(self):
        self.replies.extend(map(Response, (dict(acctNo=ACCOUNT),
                                          dict(acnt_evlt_remn_indv_tot=[HELD]), FUNDS)))
        result = self.api.balances()
        self.assertEqual([r[3]["api-id"] for r in self.requests], ["ka00001","kt00018","kt00001"])
        self.assertEqual((result["deposit"],result["cash"],result["held"]),(10000000,9821950,1))
        self.assertNotIn(ACCOUNT,repr(result))

    def test_query_empty_unrelated_positions_never_escape(self):
        self.replies.extend(map(Response, (
            dict(acctNo=ACCOUNT), dict(acnt_ord_cntr_prst_array=[]), dict(oso=[]),
            dict(acnt_evlt_remn_indv_tot=[dict(HELD, stk_cd="A000660")]), FUNDS)))
        snapshot = self.api.query()
        self.assertEqual((snapshot["pending"], snapshot["history"], snapshot["held"]), ([], [], 0))
        self.assertNotIn("000660", repr(snapshot))

    def test_full_history_amend_cancel_with_unique_execution_and_costs(self):
        pending = dict(HISTORY, ord_no="0000102", ord_uv="000159000", cntr_no="0000000",
                       cntr_qty="0000000000", cntr_uv="0000000000", acpt_tp="접수")
        amend = dict(pending, ord_no="0000103", orig_ord_no="0000102", ord_uv="158000",
                     mdfy_cncl_tp="정정주문")
        cancel = dict(pending, ord_no="0000104", orig_ord_no="0000103", ord_uv="0000000000",
                      mdfy_cncl_tp="취소주문")
        rows = [cancel, amend, pending, HISTORY]
        self.replies.extend(map(Response, (
            dict(acctNo=ACCOUNT), dict(acnt_ord_cntr_prst_array=rows), dict(oso=[]),
            dict(cntr=[COST]), dict(acnt_evlt_remn_indv_tot=[HELD]), FUNDS)))
        history = self.api.query()["history"]
        self.assertEqual([item["operation"] for item in history], ["cancel", "amend", "submit", "submit"])
        self.assertEqual([item["units"] for item in history], [0, 0, 0, 1])
        self.assertEqual(history[0]["original"], history[1]["order"])
        self.assertEqual(history[1]["original"], history[2]["order"])
        self.assertEqual(history[3]["fee"], 50)

    def test_mock_completed_order_echo_is_not_a_fill(self):
        base = dict(HISTORY, acpt_tp="주문완료", mdfy_cncl_tp="일반", cntr_no="0000101")
        idle = dict(base, ord_no="0000102", cntr_no="0000102", cntr_qty="0000000000",
                    cntr_uv="0000000000", ord_uv="0000159000")
        amend = dict(idle, ord_no="0000103", cntr_no="0000103", orig_ord_no="0000102",
                     mdfy_cncl_tp="정정", ord_uv="0000158000")
        cancel = dict(idle, ord_no="0000104", cntr_no="0000104", orig_ord_no="0000103",
                      mdfy_cncl_tp="취소", ord_uv="0000000000")
        self.replies.extend(map(Response, (
            dict(acctNo=ACCOUNT), dict(acnt_ord_cntr_prst_array=[cancel, amend, idle, base]),
            dict(oso=[]), dict(cntr=[COST]), dict(acnt_evlt_remn_indv_tot=[HELD]), FUNDS)))
        history = self.api.query()["history"]
        self.assertEqual([item["operation"] for item in history], ["cancel","amend","submit","submit"])
        self.assertEqual([item["fill"] for item in history], ["0000000"]*3+["0000101"])
        self.assertEqual([item["units"] for item in history], [0,0,0,1])
        self.assertEqual(history[-1]["fee"], 50)
        self.assertTrue(all(path == "/api/dostk/acnt" for _,path,_,_ in self.requests))

    def test_echo_exception_requires_complete_consistent_evidence(self):
        base = dict(HISTORY, acpt_tp="주문완료", mdfy_cncl_tp="일반", cntr_no="0000101",
                    cntr_qty="0000000000", cntr_uv="0000000000")
        for change in (dict(acpt_tp="체결"), dict(cntr_no="0000123"), dict(cntr_qty="1"),
                       dict(cntr_uv="178000"), dict(cntr_qty=""), dict(cntr_uv=""),
                       dict(acpt_tp="접수"), dict(orig_ord_no="0000098")):
            with self.subTest(change=change), self.assertRaises(wire.MockError):
                wire._parse("kt00009", wire._history, [dict(base, **change)], [])

    def test_missing_costs_never_invent_zero_and_conflicts_block(self):
        rows = wire._history([HISTORY], [])
        wire._costs(rows, [dict(COST, tdy_trde_cmsn="", tdy_trde_tax="")])
        self.assertIsNone(rows[0]["fee"])
        self.assertIsNone(rows[0]["tax"])
        for costs in ([COST, COST], [dict(COST, cntr_pric="1")], [dict(COST, cntr_qty="2")]):
            with self.assertRaises(wire.MockError):
                wire._parse("ka10076", wire._costs, rows, costs)

    def test_daily_totals_not_attributed_across_multiple_fills(self):
        second = dict(HISTORY, ord_no="0000102", cntr_no="0000010")
        other_cost = dict(COST, ord_no="0000102")
        for history, costs in (([HISTORY, second], [COST, other_cost]),
                               ([HISTORY, second], [COST]),
                               ([HISTORY], [COST, other_cost]),
                               ([HISTORY], [other_cost, COST]),
                               ([dict(HISTORY, ord_qty="2", cntr_qty="2")], [COST])):
            rows = wire._history(history, [])
            wire._costs(rows, costs)
            self.assertTrue(all(item["fee"] is item["tax"] is None for item in rows))

    def test_blank_execution_fields_require_an_unfilled_acknowledgement(self):
        for operation in ("정정주문", "취소주문"):
            row = dict(HISTORY, orig_ord_no="0000100", acpt_tp="확인", mdfy_cncl_tp=operation,
                       cntr_no=" ", cntr_qty="", cntr_uv=" ")
            for fields in ({}, {"cntr_no":"0"}, {"cntr_qty":"0"}, {"cntr_uv":"000000"}):
                item, = wire._history([dict(row, **fields)], [])
                self.assertEqual((item["fill"], item["units"], item["execution"]), ("0000000", 0, 0))
            for fields in ({"acpt_tp":"체결"}, {"cntr_qty":"1"}, {"cntr_uv":"178000"},
                           {"cntr_no":"1"}, {"cntr_no":"1","cntr_uv":"178000"},
                           {"cntr_no":"1","cntr_qty":"1"}):
                with self.assertRaises(wire.MockError):
                    wire._parse("kt00009", wire._history, [dict(row, **fields)], [])

    def test_amendment_and_cancel_conflicting_exchange_are_unknown(self):
        self.account()
        for op, price, field in (("amend", 158000, "mdfy_qty"), ("cancel", 0, "cncl_qty")):
            self.replies.append(Response(dict(ord_no="0000103", base_orig_ord_no="0000102",
                                              dmst_stex_tp="NXT", **{field:"1"})))
            with self.assertRaises(wire.Unknown):
                self.send(op, price, original="0000102", root="0000102")
            with self.assertRaises(wire.MockError):
                self.send(op, price, original="0000102", root="0000102")
        self.assertEqual(len(self.requests), 2)

    def test_malformed_account_changed_account_and_negative_remaining_blocked(self):
        self.account()
        self.replies.extend(map(Response, (dict(acctNo="22222222"), dict(acctNo=ACCOUNT+";99999999"),
                                           dict(oso=[dict(PENDING, oso_qty="-1")]))))
        for method in (self.api.account, self.api.account, self.api.pending):
            with self.assertRaises(wire.MockError) as denied:
                method()
            self.assertNotIn(ACCOUNT, str(denied.exception))
        with self.assertRaises(wire.MockError):
            self.send()
        self.assertFalse(any(r[1].endswith("ordr") for r in self.requests))

    def test_expected_suffix_uses_displayed_digits_without_changing_account_binding(self):
        for value in (ACCOUNT, ACCOUNT + "56"):
            api = wire.KiwoomMock54("synthetic-key", "synthetic-secret")
            self.replies.extend(Response(dict(acctNo=value)) for _ in range(2))
            before = len(self.requests)
            alias = api.account(expected_suffix="1234")
            self.assertEqual(len(self.requests), before + 1)
            self.assertEqual(api.account(), alias)
        self.assertEqual([r[3]["api-id"] for r in self.requests], ["ka00001"] * 4)

    def test_expected_suffix_mismatch_disarms_previously_bound_session(self):
        value = ACCOUNT + "56"
        self.replies.extend(Response(dict(acctNo=value)) for _ in range(2))
        self.api.account()
        with self.assertRaises(wire.MockError) as caught:
            self.api.account(expected_suffix="3456")
        self.assertEqual(caught.exception.code, "account_mismatch")
        self.assertNotIn("1234", str(caught.exception))
        self.assertNotIn("3456", str(caught.exception))
        with self.assertRaises(wire.MockError):
            self.send()
        self.assertEqual([r[3]["api-id"] for r in self.requests], ["ka00001"] * 2)

    def test_expected_suffix_format_rejected_before_io(self):
        for invalid in ("", "123", "12345", "１２３４", "1234 ", " 1234", 1234, False):
            with self.assertRaises(wire.MockError) as caught:
                self.api.account(expected_suffix=invalid)
            self.assertEqual(caught.exception.code, "account_suffix")
        self.assertFalse(self.requests)

    def test_incompatible_history_and_unrelated_exchange(self):
        for row in (dict(HISTORY, cntr_no=""), dict(HISTORY, dmst_stex_tp="NXT"),
                    dict(HISTORY, acpt_tp="거부"), dict(HISTORY, cntr_uv="178200"),
                    dict(HISTORY, cntr_qty="2"), dict(HISTORY, stk_cd="000660")):
            with self.assertRaises(wire.MockError):
                wire._parse("kt00009", wire._history, [row], [])

    def test_pagination_and_loop_guard(self):
        page = Response(dict(oso=[PENDING]), {"cont-yn": "Y", "next-key": "cursor"})
        self.replies.extend([page, Response(dict(oso=[]))])
        self.assertEqual(len(self.api.pending()), 1)
        self.assertEqual(self.requests[1][3]["next-key"], "cursor")
        self.assertEqual(self.requests[1][3]["cont-yn"], "Y")
        self.replies.extend([page, page])
        with self.assertRaises(wire.MockError):
            self.api.pending()

    def test_unbound_sell_symbol_and_over_budget_never_send(self):
        with self.assertRaises(wire.MockError):
            self.send()
        self.account()
        for bad in (dict(op="sell"), dict(side="sell"), dict(symbol="000660"), dict(price=0),
                    dict(price=200001), dict(qty=2), dict(qty=True), dict(op="amend"),
                    dict(op="cancel", original="0000000", root="0000000")):
            with self.assertRaises(wire.MockError):
                self.send(**bad)
        self.assertFalse(self.requests or self.trace)

    def test_last_gate_after_tls_then_one_shot_krx_post(self):
        self.account()
        with self.assertRaises(wire.MockError):
            self.send(allowed=lambda: False)
        self.assertEqual(self.trace, ["tls", "close"])
        self.trace.clear()
        self.replies.append(Response(dict(ord_no="0000101", dmst_stex_tp="KRX")))
        self.assertEqual(self.send(), "0000101")
        self.assertEqual(self.trace, ["tls", "gate", "post", "close"])
        method, path, body, headers = self.requests[0]
        self.assertEqual((method, path, headers["api-id"]), ("POST", "/api/dostk/ordr", "kt10000"))
        self.assertEqual(body, dict(dmst_stex_tp="KRX", stk_cd=SYMBOL, ord_qty="1", trde_tp="0",
                                    ord_uv="178100", cond_uv=""))

    def test_original_chain_and_cancel_quantity(self):
        self.account()
        self.replies.extend(map(Response, (dict(ord_no="0000102", dmst_stex_tp="KRX"),
                                           dict(ord_no="0000103", base_orig_ord_no="0000102", mdfy_qty="1"),
                                           dict(ord_no="0000104", base_orig_ord_no="0000102", cncl_qty="1"))))
        root = self.send(price=159000)
        amended = self.send("amend", 158000, original=root, root=root)
        self.assertEqual(self.send("cancel", 0, original=amended, root=root), "0000104")
        self.assertEqual([r[3]["api-id"] for r in self.requests], ["kt10000", "kt10002", "kt10003"])
        self.assertEqual(self.requests[-1][2],
                         dict(dmst_stex_tp="KRX", stk_cd=SYMBOL, orig_ord_no="0000103", cncl_qty="1"))
        with self.assertRaises(wire.MockError):
            self.send("cancel", 0, original=amended, root=root)
        self.assertEqual(len(self.requests), 3)

    def test_two_one_share_submissions_maximum(self):
        self.account()
        for order in ("0000101", "0000102"):
            self.replies.append(Response(dict(ord_no=order, dmst_stex_tp="KRX")))
            self.assertEqual(self.send(), order)
        with self.assertRaises(wire.MockError):
            self.send()
        self.assertEqual(len(self.requests), 2)

    def test_no_redirect_no_retry_no_secret_echo(self):
        self.account()
        self.replies.extend([Response({}, {"Location": "https://example.invalid"}, 302),
                             TimeoutError("synthetic-secret")])
        for _ in range(2):
            with self.assertRaises(wire.Unknown) as denied:
                self.send()
            self.assertNotIn("synthetic-secret", str(denied.exception))
        self.assertEqual(len(self.requests), 2)

    def test_mutation_malformed_or_duplicate_json_never_retried(self):
        self.account()
        self.replies.extend([Response(b'{"return_code":0,"return_code":0}'),
                             Response(dict(ord_no="0000101", dmst_stex_tp="KRX"), {"api-id":"kt10001"})])
        for _ in range(2):
            with self.assertRaises(wire.Unknown):
                self.send()
        self.assertEqual(len(self.requests), 2)

    def test_tag_only_and_cash_capacity(self):
        err = wire.Rejected("20", "kt10000", "개인정보99999999 [2000](RC5006:비공개)")
        self.assertEqual(err.reason_code, "RC5006")
        self.assertNotIn("비공개", str(err))
        self.assertIsNone(wire.Rejected("20", "kt10000", "CODE=12345678").reason_code)
        self.replies.append(Response(dict(min_ord_alowq="000000000001")))
        self.assertEqual(self.api.cash_capacity(179000), 1)
        with self.assertRaises(wire.MockError):
            self.api.cash_capacity(200001)

    def test_invalid_ack_and_explicit_rejection(self):
        self.account()
        self.replies.extend((Response(b'{"return_code":31,"return_msg":"private"}'),
                             Response(dict(ord_no="0000000", dmst_stex_tp="KRX"))))
        with self.assertRaises(wire.Rejected) as denied:
            self.send()
        self.assertEqual(denied.exception.code, "31")
        self.assertNotIn("private", str(denied.exception))
        with self.assertRaises(wire.Unknown):
            self.send()
        self.assertEqual(len(self.requests), 2)
