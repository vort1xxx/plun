import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from core import vless

LINK = "vless://11111111-2222-4333-8444-555555555555@example.org:443?security=reality&type=tcp&encryption=none&pbk=" + "A" * 43 + "&sni=example.org&sid=abcd&fp=firefox&flow=xtls-rprx-vision"


class VlessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = {"playerok": {"api": {"proxy": "127.0.0.2:3128"}}, "telegram": {"api": {"proxy": ""}}}

    def test_parser(self):
        node = vless.parse_vless(LINK)
        self.assertEqual(node['address'], 'example.org')
        self.assertEqual(node['port'], 443)
        self.assertEqual(node['flow'], 'xtls-rprx-vision')
        self.assertEqual(node['fingerprint'], 'firefox')
        self.assertEqual(node['shortId'], 'abcd')

    def test_parser_rejects_bad_transport_secret_safe(self):
        for link in (LINK.replace('type=tcp', 'type=ws'), LINK.replace('security=reality', 'security=tls'),
                     LINK.replace('sid=abcd', 'sid=xyz'), LINK + '&sni=duplicate', 'vless://secret'):
            with self.subTest(link=link):
                with self.assertRaises(ValueError) as error:
                    vless.parse_vless(link)
                self.assertNotIn('secret', str(error.exception))
                self.assertNotIn('11111111', str(error.exception))

    def test_config_uses_authenticated_loopback_only(self):
        config = vless.xray_config(LINK, 18090, 'secret')
        inbound, = config['inbounds']
        outbound, = config['outbounds']
        self.assertEqual(inbound['listen'], '127.0.0.1')
        self.assertEqual(inbound['settings']['accounts'], [{'user':'plun','pass':'secret'}])
        self.assertEqual(outbound['protocol'], 'vless')
        self.assertEqual(outbound['streamSettings']['security'], 'reality')
        self.assertEqual(outbound['settings']['vnext'][0]['address'], 'example.org')

    def test_private_atomic_storage_and_no_link_default(self):
        self.assertIsNone(vless.read_link(self.root))
        vless.save_link(self.root, LINK)
        path = vless.link_path(self.root)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(vless.read_link(self.root), LINK)
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertFalse((self.root/'bot_settings').exists())

    def test_bad_config_does_not_fall_back(self):
        path = vless.link_path(self.root)
        path.parent.mkdir(parents=True)
        path.write_text('{broken')
        with self.assertRaises(RuntimeError):
            vless.read_link(self.root)

    def test_defaults_unchanged(self):
        with patch.object(vless, 'read_link', return_value=None):
            self.assertEqual(vless.effective_proxy(self.config, 'playerok'), '127.0.0.2:3128')
            self.assertIsNone(vless.effective_proxy(self.config, 'telegram'))

    def test_active_transport_overrides_both_even_if_child_dead(self):
        runtime = Mock(proxy='plun:pw@127.0.0.1:18090')
        runtime.process.poll.return_value = 1
        with patch.object(vless, '_runtime', runtime):
            for source in ('telegram', 'playerok'):
                self.assertEqual(vless.effective_proxy(self.config, source), runtime.proxy)

    def test_enabled_but_not_started_fails_closed(self):
        with patch.object(vless, 'read_link', return_value=LINK), self.assertRaises(RuntimeError):
            vless.effective_proxy(self.config, 'telegram')

    def test_failed_candidate_preserves_previous_link(self):
        vless.save_link(self.root, LINK)
        candidate = Mock()
        candidate.check.side_effect = RuntimeError('offline')
        with patch.object(vless, 'install_xray', return_value=Path('xray')), patch.object(vless, 'Tunnel', return_value=candidate):
            with self.assertRaises(RuntimeError):
                vless.set_link(self.root, LINK.replace('example.org', 'new.example.org'))
        candidate.close.assert_called_once()
        self.assertEqual(vless.read_link(self.root), LINK)

    def test_successful_candidate_checks_all_hosts_then_saves(self):
        candidate = Mock()
        with patch.object(vless, 'install_xray', return_value=Path('xray')), patch.object(vless, 'Tunnel', return_value=candidate):
            vless.set_link(self.root, LINK)
        self.assertEqual([call.args for call in candidate.check.call_args_list], [('api.telegram.org',),('playerok.com',),('ws.playerok.com',)])
        candidate.close.assert_called_once()
        self.assertEqual(vless.read_link(self.root), LINK)

    def test_start_stop_runtime_and_restore_process_environment(self):
        vless.save_link(self.root, LINK)
        binary = vless.folder(self.root) / 'plun-xray'
        binary.write_text('test')
        binary.chmod(0o700)
        child = Mock(proxy='plun:pw@127.0.0.1:18090')
        child.process.poll.return_value = None
        original = {key:os.environ.get(key) for key in vless.PROXY_KEYS}
        with patch.object(vless, 'Tunnel', return_value=child) as launch:
            try:
                vless.start_runtime(self.root)
                vless.start_runtime(self.root)
                launch.assert_called_once()
                self.assertEqual(os.environ['HTTPS_PROXY'], 'http://'+child.proxy)
                self.assertEqual(os.environ['NO_PROXY'], '')
            finally:
                vless.stop_runtime()
        child.close.assert_called_once()
        self.assertEqual({key:os.environ.get(key) for key in vless.PROXY_KEYS}, original)

    def test_missing_binary_is_not_direct_connection(self):
        vless.save_link(self.root, LINK)
        with self.assertRaises(RuntimeError):
            vless.start_runtime(self.root)

    def test_configuration_not_in_export_or_deploy_archive(self):
        from deploy import protected
        self.assertTrue(protected('.deploy/vless/link.json'))
        text = (vless.ROOT/'core/configs.py').read_text()
        self.assertNotIn('".deploy"', text.split('FULL_EXPORT_DIRS = ')[1].split('\n')[0])


if __name__ == '__main__':
    unittest.main()
