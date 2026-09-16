"""Offline checks of the parts that decide money: decimals, double-counting,
the QR link, unique amounts, the Gateway offer. No network.

    python -m unittest discover -s tests
"""
import os
import sys
import unittest
from decimal import Decimal
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "agents"), os.path.join(ROOT, "people")]
os.environ.setdefault("PAY_TO", "0xf68bc1098469356eb57e70db9fed0bb524707132")

import arc  # noqa: E402
import checkout  # noqa: E402
import server  # noqa: E402

PAY_TO = os.environ["PAY_TO"]
TX = "0x" + "9a" * 32


def log(value, emitter=arc.SYSTEM_EMITTER, to=PAY_TO):
    return {"address": emitter.lower(), "data": hex(value), "transactionHash": TX, "blockNumber": "0x10",
            "topics": [arc.TRANSFER_TOPIC, "0x" + arc.word("0x" + "11" * 20), "0x" + arc.word(to)]}


GATEWAY_ROW = {"network": "eip155:5042", "scheme": "exact", "extra": {
    "name": "GatewayWalletBatched", "version": "1",
    "verifyingContract": "0x77777777dcc4d5a8b6e418fd04d8997ef11000ee",
    "minValiditySeconds": 604800,
    "assets": [{"symbol": "USDC", "address": arc.USDC, "decimals": 6}]}}


class Reading(unittest.TestCase):
    def test_system_log_is_converted_from_18_to_6_decimals(self):
        t = arc.transfer_from_log(log(100_000 * 10**12), PAY_TO)
        self.assertEqual((t["units"], t["exact"]), (100_000, True))

    def test_the_erc20_contract_log_is_ignored_so_a_transfer_counts_once(self):
        self.assertIsNone(arc.transfer_from_log(log(100_000, emitter=arc.USDC), PAY_TO))

    def test_a_sub_micro_remainder_is_not_an_exact_amount(self):
        self.assertFalse(arc.transfer_from_log(log(100_000 * 10**12 + 1), PAY_TO)["exact"])

    def test_money_to_someone_else_is_not_ours(self):
        self.assertIsNone(arc.transfer_from_log(log(10**17, to="0x" + "22" * 20), PAY_TO))


class Checkout(unittest.TestCase):
    def setUp(self):
        checkout._reservations.clear()
        checkout._used_tx.clear()
        checkout.PAY_TO = PAY_TO

    def test_the_link_is_an_erc20_transfer_on_arc_in_6_decimals(self):
        r = checkout.reserve(Decimal("0.10"))
        self.assertEqual(r["uri"], f"ethereum:{arc.USDC}@5042/transfer?address={PAY_TO}&uint256=100000")

    def test_two_open_reservations_never_share_an_amount(self):
        a, b = checkout.reserve(Decimal("0.10")), checkout.reserve(Decimal("0.10"))
        self.assertNotEqual(a["units"], b["units"])

    def test_one_transfer_pays_one_reservation(self):
        a = checkout.reserve(Decimal("0.10"))
        t = arc.transfer_from_log(log(a["units"] * 10**12), PAY_TO)
        self.assertTrue(checkout._settle(a["id"], t))
        b = checkout.reserve(Decimal("0.10"))
        checkout._reservations[b["id"]]["units"] = a["units"]
        self.assertFalse(checkout._settle(b["id"], t))


class AgentOffer(unittest.TestCase):
    def setUp(self):
        server._gateway_row = {}
        server.PAY_TO = PAY_TO

    def test_the_offer_signs_for_gateway_wallet_for_a_week(self):
        with mock.patch.object(arc, "gateway_kind", return_value=GATEWAY_ROW):
            e = server.requirements()
        self.assertEqual(e["network"], "eip155:5042")
        self.assertEqual(e["amount"], "10000")
        self.assertEqual(e["extra"]["verifyingContract"], GATEWAY_ROW["extra"]["verifyingContract"])
        self.assertGreaterEqual(e["maxTimeoutSeconds"], 604800)

    def test_no_offer_when_gateway_does_not_list_usdc_on_arc(self):
        with mock.patch.object(arc, "gateway_kind", return_value={}):
            with self.assertRaises(server.Refused):
                server.requirements()


if __name__ == "__main__":
    unittest.main()
