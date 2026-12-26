import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import simulator


@patch.dict(os.environ, {"XCODE_RUNNER_SIMULATOR_TEMPLATES": ""})
class SimulatorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state = Path(self.temporary.name) / "state.json"
        self.environment = Path(self.temporary.name) / "environment"
        self.inventory = json.dumps({"devices": {
            "com.apple.CoreSimulator.SimRuntime.iOS-27-0": [
                {"udid": "existing", "name": "iPhone 17", "deviceTypeIdentifier": "type", "isAvailable": True}
            ]
        }})

    def test_preparation_starts_boot_without_waiting_and_uses_a_new_owned_device(self):
        with patch.object(simulator, "simctl", side_effect=[self.inventory, "owned\n", ""]) as command:
            simulator.prepare(self.state, "platform=iOS Simulator,id=existing,arch=arm64", self.environment)
        self.assertEqual(command.call_args_list[-1].args, ("boot", "owned"))
        self.assertEqual(json.loads(self.state.read_text()), {"udid": "owned"})
        self.assertIn("DESTINATION=platform=iOS Simulator,id=owned,arch=arm64", self.environment.read_text())
        with patch.object(simulator, "simctl") as command:
            simulator.wait(self.state)
            simulator.cleanup(self.state)
        self.assertEqual(command.call_args_list[0].args, ("bootstatus", "owned", "-b"))
        self.assertEqual(command.call_args_list[1].args, ("delete", "owned"))
        self.assertFalse(self.state.exists())

    def test_boot_failure_keeps_the_owned_identifier_for_cleanup(self):
        with patch.object(simulator, "simctl", side_effect=["owned", subprocess.CalledProcessError(1, "boot")]) as command:
            with self.assertRaises(subprocess.CalledProcessError):
                simulator.prepare(self.state, "platform=iOS Simulator,name=iPhone 17,OS=27.3", self.environment)
        self.assertEqual(command.call_args_list[0].args, ("create", "CI test simulator", "iPhone 17", "iOS 27.3"))
        with patch.object(simulator, "simctl") as command:
            simulator.cleanup(self.state)
        command.assert_called_once_with("delete", "owned")

    def test_template_preparation_resolves_display_names_and_keeps_owned_device_cleanup(self):
        runtime = {
            "name": "iOS 27.3", "identifier": "com.apple.CoreSimulator.SimRuntime.iOS-27-3", "isAvailable": True,
            "supportedDeviceTypes": [
                {"name": "iPhone 18 Pro", "identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro"},
                {"name": "iPhone 17", "identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-17"},
            ],
        }
        with patch.dict(os.environ, {"XCODE_RUNNER_SIMULATOR_TEMPLATES": "/templates"}), \
                patch.object(simulator.subprocess, "check_output", side_effect=[json.dumps({"runtimes": [runtime]}), "cloned\n"]) as command, \
                patch.object(simulator.subprocess, "run") as action:
            simulator.prepare(self.state, "platform=iOS Simulator,name=iPhone 17,OS=27.3,arch=arm64", self.environment)
        self.assertEqual(command.call_args.args[0], [
            "/Applications/XcodeHomeRunner.app/Contents/Helpers/xcode-runner", "pool", "create-simulator",
            "CI test simulator", "com.apple.CoreSimulator.SimDeviceType.iPhone-17", "com.apple.CoreSimulator.SimRuntime.iOS-27-3",
        ])
        action.assert_called_once_with(["xcrun", "simctl", "boot", "cloned"], check=True, timeout=60)
        self.assertIn("DESTINATION=platform=iOS Simulator,id=cloned,arch=arm64", self.environment.read_text())
        with patch.object(simulator, "simctl") as command:
            simulator.cleanup(self.state)
        command.assert_called_once_with("delete", "cloned")

    def test_unresolved_or_ambiguous_names_keep_the_original_selectors(self):
        runtime = {
            "name": "iOS 27.3", "identifier": "runtime", "isAvailable": True,
            "supportedDeviceTypes": [{"name": "iPhone 17", "identifier": "type"}],
        }
        inventories = [[], [dict(runtime, isAvailable=False)], [dict(runtime, name="iOS 27.0")],
                       [dict(runtime, buildversion="24C5037i"), dict(runtime, buildversion="24C64")]]
        for inventory in inventories:
            with self.subTest(inventory=inventory), patch.dict(os.environ, {"XCODE_RUNNER_SIMULATOR_TEMPLATES": "/templates"}), \
                    patch.object(simulator, "simctl", return_value=json.dumps({"runtimes": inventory})):
                self.assertEqual(simulator.simulator_type({"name": "iPhone 17", "OS": "27.3"}), ("iPhone 17", "iOS 27.3"))

    def test_cleanup_without_preparation_does_not_touch_existing_devices(self):
        with patch.object(simulator, "simctl") as command:
            simulator.cleanup(self.state)
        command.assert_not_called()

    def test_boot_wait_failure_is_not_a_success_and_preserves_cleanup_state(self):
        self.state.write_text(json.dumps({"udid": "owned"}))
        with patch.object(simulator, "simctl", side_effect=subprocess.TimeoutExpired("bootstatus", 300)):
            with self.assertRaises(subprocess.TimeoutExpired):
                simulator.wait(self.state)
        self.assertTrue(self.state.exists())

    def test_cleanup_failure_is_reported_and_keeps_the_owned_identifier(self):
        self.state.write_text(json.dumps({"udid": "owned"}))
        with patch.object(simulator, "simctl", side_effect=subprocess.CalledProcessError(1, "delete")):
            with self.assertRaises(subprocess.CalledProcessError):
                simulator.cleanup(self.state)
        self.assertTrue(self.state.exists())

    def test_create_without_templates_keeps_the_original_command(self):
        for environment in ({}, {"XCODE_RUNNER_SIMULATOR_TEMPLATES": ""}):
            with self.subTest(environment=environment), patch.dict(os.environ, environment, clear=True), \
                    patch.object(simulator.subprocess, "check_output", return_value="owned\n") as command:
                self.assertEqual(simulator.simctl("create", "CI", "type", "runtime", capture=True), "owned\n")
                command.assert_called_once_with(["xcrun", "simctl", "create", "CI", "type", "runtime"], text=True, timeout=60)

    def test_template_create_failure_is_not_retried_as_an_ordinary_create(self):
        with patch.dict(os.environ, {"XCODE_RUNNER_SIMULATOR_TEMPLATES": "/templates"}), \
                patch.object(simulator.subprocess, "check_output", side_effect=subprocess.CalledProcessError(7, "create")) as command:
            with self.assertRaises(subprocess.CalledProcessError):
                simulator.simctl("create", "CI", "type", "runtime", capture=True)
        self.assertEqual(command.call_count, 1)
        self.assertEqual(command.call_args.args[0], [
            "/Applications/XcodeHomeRunner.app/Contents/Helpers/xcode-runner",
            "pool", "create-simulator", "CI", "type", "runtime",
        ])

    def test_template_clone_diagnostic_stays_on_stderr_when_creation_succeeds(self):
        program = """
import subprocess
import sys
import simulator
original_output = subprocess.check_output
def output(command, **options):
    assert command[:3] == ["/Applications/XcodeHomeRunner.app/Contents/Helpers/xcode-runner", "pool", "create-simulator"]
    return original_output([sys.executable, "-c", "import sys; print('owned'); print('Cloned a clean Simulator template.', file=sys.stderr)"], **options)
subprocess.check_output = output
print(simulator.simctl("create", "CI", "type", "runtime", capture=True), end="")
"""
        result = subprocess.run(
            [sys.executable, "-c", program], cwd=Path(__file__).resolve().parent,
            env=dict(os.environ, XCODE_RUNNER_SIMULATOR_TEMPLATES="/templates"),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.endswith("owned\n"))
        self.assertNotIn("Cloned a clean Simulator template.", result.stdout)
        self.assertEqual(result.stderr, "Cloned a clean Simulator template.\n")

    def test_action_output_survives_failure(self):
        fake_bin = Path(self.temporary.name) / "bin"
        fake_bin.mkdir()
        fake_xcrun = fake_bin / "xcrun"
        fake_xcrun.write_text("#!/bin/sh\nprintf 'Waiting on DataMigration\\n'\nexit 7\n")
        fake_xcrun.chmod(0o755)
        result = subprocess.run(
            [sys.executable, "-c", "import simulator; simulator.simctl('bootstatus', 'owned', '-b')"],
            cwd=Path(__file__).resolve().parent,
            env=dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
            capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Waiting on DataMigration", result.stdout)
        self.assertIn("CalledProcessError", result.stderr)
