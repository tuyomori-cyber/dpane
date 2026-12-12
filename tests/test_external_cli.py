import contextlib
import io
import json
import unittest
from unittest.mock import Mock, patch

from gi.repository import GLib
import external_cli
import app


class ExternalCliTests(unittest.TestCase):
    def test_syntax_error_does_not_start_gui(self):
        with patch.object(external_cli.Gio, "bus_get_sync") as bus, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(external_cli.main(["--unsupported"]), 2)
            bus.assert_not_called()

    def test_acceptance_result_is_returned(self):
        response = Mock()
        response.unpack.return_value = (json.dumps({"code": 1, "message": "rejected\n"}),)
        with patch.object(external_cli.Gio, "bus_get_sync"), patch.object(external_cli, "_owner", return_value=":1.1"), \
             patch.object(external_cli, "_call", side_effect=[None, response]) as call, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(external_cli.main(["/a", "/missing"]), 1)
            self.assertEqual(err.getvalue(), "rejected\n")
            self.assertEqual(call.call_count, 2)

    def test_lost_reply_is_unknown_and_never_resent(self):
        with patch.object(external_cli.Gio, "bus_get_sync"), patch.object(external_cli, "_owner", return_value=":1.1"), \
             patch.object(external_cli, "_call", side_effect=[None, GLib.Error("disconnected")]) as call, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(external_cli.main(["/a"]), 3)
            self.assertEqual(call.call_count, 2)
            self.assertIn("重複", err.getvalue())

    def test_shutdown_rejection_is_returned_without_queueing(self):
        application = Mock()
        application.shutting_down = True
        invocation = Mock()
        params = GLib.Variant("(s)", (json.dumps({"arguments": ["/a"], "cwd": "/"}),))
        app.DirGroupApplication.on_external_method(application, None, None, None, None, "Submit", params, invocation)
        result = json.loads(invocation.return_value.call_args.args[0].unpack()[0])
        self.assertEqual(result["code"], 1)
        application.batch_validator.submit.assert_not_called()

    def test_malformed_batch_is_rejected_before_queueing(self):
        application = Mock()
        application.shutting_down = False
        invocation = Mock()
        params = GLib.Variant("(s)", ('{"arguments": [1], "cwd": "/"}',))
        app.DirGroupApplication.on_external_method(application, None, None, None, None, "Submit", params, invocation)
        result = json.loads(invocation.return_value.call_args.args[0].unpack()[0])
        self.assertEqual(result["code"], 1)
        application.batch_validator.submit.assert_not_called()

    def test_reply_waits_for_validation_and_returns_the_acceptance_result(self):
        application = Mock()
        application.shutting_down = False
        application.batch_validator.submit.return_value = True
        invocation = Mock()
        params = GLib.Variant("(s)", (json.dumps({"arguments": ["./a"], "cwd": "/work"}),))
        app.DirGroupApplication.on_external_method(application, None, None, None, None, "Submit", params, invocation)
        invocation.return_value.assert_not_called()
        args, cwd, complete = application.batch_validator.submit.call_args.args
        self.assertEqual(args, ["./a"])
        self.assertEqual(str(cwd), "/work")

        def finish(reply, _batch):
            reply.printerr_literal("missing\n")
            reply.set_exit_status(1)
        application.finish_external_batch.side_effect = finish
        complete(Mock())
        result = json.loads(invocation.return_value.call_args.args[0].unpack()[0])
        self.assertEqual(result, {"code": 1, "message": "missing\n"})


if __name__ == "__main__":
    unittest.main()
