import importlib.util
import base64
import json
from pathlib import Path
import sqlite3
import sys
import threading
import types
import unittest
from unittest import mock
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]


class FakeQueue:
    def __init__(self):
        self.items = []

    def get(self):
        return self.items.pop(0)

    def getall(self):
        items = self.items[:]
        self.items.clear()
        return items

    def put(self, item):
        self.items.append(item)


class FakePlaylist:
    def __init__(self):
        self.items = []
        self.position = -1

    def add(self, path, listitem=None, index=None):
        if index is None:
            self.items.append(path)
        else:
            self.items.insert(index, path)

    def clear(self):
        self.items.clear()

    def getposition(self):
        return self.position

    def size(self):
        return len(self.items)


class TrackingServers(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.lookups = []

    def __getitem__(self, key):
        self.lookups.append(key)
        return super().get(key, next(iter(self.values())))


class FakeClient:
    def __init__(self, request, on_close):
        self.request = request.encode("utf-8")
        self.on_close = on_close
        self.sent = []

    def settimeout(self, timeout):
        pass

    def recv(self, size):
        return self.request

    def send(self, data):
        self.sent.append(data)

    def close(self):
        self.on_close()


class PlaybackHarness:
    def __init__(self):
        self.playlists = [FakePlaylist(), FakePlaylist()]
        self.json_calls = []
        self.resolved = []
        self.server = mock.Mock()
        self.server.ServerData = {
            "ServerId": "server-1",
            "ServerUrl": "https://emby.example",
            "AccessToken": "secret-token",
        }
        self.server.EmbySession = []
        self.server.library.SettingsLoaded = True
        self.server.API = mock.Mock()
        self.servers = TrackingServers({"server-1": self.server})
        self.db = mock.Mock()
        self.db.get_KodiId_by_EmbyId.return_value = (202, "episode")
        self.saved_modules = {}
        self.saved_attributes = []
        self._install()

    def _module(self, name, **attributes):
        module = types.ModuleType(name)
        for key, value in attributes.items():
            setattr(module, key, value)
        return module

    def _replace_module(self, name, module):
        self.saved_modules[name] = sys.modules.get(name)
        sys.modules[name] = module

    def _set_attribute(self, parent, name, value):
        existed = hasattr(parent, name)
        previous = getattr(parent, name, None)
        self.saved_attributes.append((parent, name, existed, previous))
        setattr(parent, name, value)

    def _load(self, name, relative_path):
        if name not in self.saved_modules:
            self.saved_modules[name] = sys.modules.get(name)
        spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    def _send_json(self, method, params, get_result=False):
        return self._execute_json(json.dumps({"method": method, "params": json.loads(params)}))

    def _execute_json(self, payload):
        data = json.loads(payload)
        self.json_calls.append(data)
        method = data.get("method")
        params = data.get("params", {})

        if method == "Playlist.Insert":
            item = params["item"]
            media_type = next(iter(item))
            self.playlists[params["playlistid"]].items.insert(
                params["position"], f"{media_type}:{item[media_type]}"
            )
        elif method == "Playlist.Remove":
            self.playlists[params["playlistid"]].items.pop(params["position"])
        elif method == "Playlist.GetItems":
            return {"result": {"items": [{"file": item} for item in self.playlists[params["playlistid"]].items]}}
        elif method == "JSONRPC.NotifyAll":
            return {"result": "OK"}

        return {"result": {}}

    def _install(self):
        import core
        import database
        import dialogs
        import emby
        import helper
        import hooks

        xbmc = self._module(
            "xbmc",
            Player=lambda: mock.Mock(),
            PlayList=lambda playlist_id: self.playlists[playlist_id],
            Keyboard=lambda: mock.Mock(),
            log=mock.Mock(),
            executebuiltin=mock.Mock(),
            executeJSONRPC=lambda payload: json.dumps(self._execute_json(payload)),
            getCondVisibility=lambda _condition: True,
        )
        xbmcgui = self._module("xbmcgui", getCurrentWindowId=lambda: 12005)
        xbmcplugin = self._module("xbmcplugin", setResolvedUrl=lambda *args: self.resolved.append(args))
        queue = self._module("helper.queue", Queue=FakeQueue)
        cache = self._module(
            "helper.cache",
            QueryCache={},
            get_ItemByPath=lambda _: None,
            update_querycache_userdata=mock.Mock(),
        )
        utils = self._module(
            "helper.utils",
            DebugLog=False,
            WebserviceWorkers=1,
            SystemShutdown=False,
            remotecontrol_client_control=False,
            RemoteMode=False,
            KodiTypeMapping={"episode": "episode"},
            Playlists=self.playlists,
            EmbyServers=self.servers,
            EmbyServersBan=set(),
            SendJson=self._send_json,
            SafeLock=lambda lock: lock,
            EmbyServerOnlineCondition=threading.Condition(),
            ActivateWindow=mock.Mock(),
            readFileBinary=lambda path: b"",
            start_thread=mock.Mock(),
            update_SyncPause=mock.Mock(),
            unset_SyncLock=mock.Mock(),
            closeall_ProgressBar=mock.Mock(),
            currenttime=lambda: "now",
            ItemSkipUpdate=[],
            PauseSyncDuringPlayback=False,
            PauseSyncDuringPlaybackStateChange=False,
            enableSkipCredits=False,
            skipintroembuarydesign=False,
            CustomDialogParameters=(),
            nodesreset=mock.Mock(),
            image_overlay=mock.Mock(return_value=(b"overlay-data", "image/png", "png")),
            image_text_decode=lambda value: unquote(unquote(value)),
            get_MimeType=lambda name: ("image/jpeg", name.rsplit('.', 1)[-1]),
            enableCoverArt=False,
            compressArt=False,
            ArtworkLimitations=False,
        )
        dbio = self._module(
            "database.dbio",
            DBOpenRO=lambda server_id, task: self.db,
            DBCloseRO=mock.Mock(),
        )
        listitem = self._module("emby.listitem")
        artworkcache = self._module("helper.artworkcache")
        websocket = self._module("hooks.websocket")
        xbmcvfs = self._module("xbmcvfs")
        common = self._module("core.common")
        skipintrocredits = self._module(
            "dialogs.skipintrocredits",
            SkipIntro=lambda *args: mock.Mock(dialog_open=False),
        )

        modules = {
            "xbmc": xbmc,
            "xbmcgui": xbmcgui,
            "xbmcplugin": xbmcplugin,
            "helper.utils": utils,
            "helper.queue": queue,
            "helper.cache": cache,
            "database.dbio": dbio,
            "emby.listitem": listitem,
            "helper.artworkcache": artworkcache,
            "hooks.websocket": websocket,
            "xbmcvfs": xbmcvfs,
            "core.common": common,
            "dialogs.skipintrocredits": skipintrocredits,
        }
        for name, module in modules.items():
            self._replace_module(name, module)

        for parent, name, module in (
            (helper, "utils", utils),
            (helper, "queue", queue),
            (helper, "cache", cache),
            (database, "dbio", dbio),
            (emby, "listitem", listitem),
            (helper, "artworkcache", artworkcache),
            (hooks, "websocket", websocket),
            (core, "common", common),
            (dialogs, "skipintrocredits", skipintrocredits),
        ):
            self._set_attribute(parent, name, module)

        self.playerops = self._load("helper.playerops", "helper/playerops.py")
        self._set_attribute(helper, "playerops", self.playerops)

        upnext = self._load("helper.upnext", "helper/upnext.py")
        self._set_attribute(helper, "upnext", upnext)
        self.player = self._load("helper.player", "helper/player.py")
        self._set_attribute(helper, "player", self.player)

        metadata = self._load("emby.metadata", "emby/metadata.py")
        httpcache = self._module("emby.httpcache", get=lambda payload: None)
        favorites = self._module("hooks.favorites")
        context = self._module("helper.context")
        pluginmenu = self._module("helper.pluginmenu")
        xmls = self._module(
            "helper.xmls", load_defaultvideosettings=lambda: {}
        )
        for name, module in (
            ("emby.httpcache", httpcache),
            ("hooks.favorites", favorites),
            ("helper.context", context),
            ("helper.pluginmenu", pluginmenu),
            ("helper.xmls", xmls),
        ):
            self._replace_module(name, module)

        for parent, name, module in (
            (emby, "metadata", metadata),
            (emby, "httpcache", httpcache),
            (hooks, "favorites", favorites),
            (helper, "context", context),
            (helper, "pluginmenu", pluginmenu),
            (helper, "xmls", xmls),
        ):
            self._set_attribute(parent, name, module)

        self.webservice = self._load("hooks.webservice", "hooks/webservice.py")
        self._set_attribute(hooks, "webservice", self.webservice)
        self.http = self._load("emby.http", "emby/http.py")
        self._set_attribute(emby, "http", self.http)
        self.http_common = self._load("emby.http_common", "emby/http_common.py")
        self._set_attribute(emby, "http_common", self.http_common)
        self.api = self._load("emby.api", "emby/api.py")
        self._set_attribute(emby, "api", self.api)
        self.utils = utils
        self.utils.start_thread.reset_mock()
        self.pluginmenu = pluginmenu

    def close(self):
        for parent, name, existed, previous in reversed(self.saved_attributes):
            if existed:
                setattr(parent, name, previous)
            else:
                delattr(parent, name)

        for name, previous in self.saved_modules.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous

    def handoff_query(self, query):
        request = "EVENT video;1;?" + query
        client = FakeClient(
            request,
            lambda: setattr(self.webservice, "Running", False),
        )
        self.webservice.WorkerQueue.items = [client]
        self.webservice.Running = True
        self.webservice.worker_Query(0)
        return client

    def handoff(self, item_id="2"):
        return self.handoff_query(f"mode=play&server=server-1&item={item_id}")

    def picture(self, path):
        client = FakeClient(
            f"GET {path} HTTP/1.1",
            lambda: setattr(self.webservice, "Running", False),
        )
        self.webservice.WorkerQueue.items = [client]
        self.webservice.Running = True
        self.webservice.worker_Query(0)
        return client


class UpNextPlaybackIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.harness = PlaybackHarness()
        self.addCleanup(self.harness.close)
        self.play_url = (
            "plugin://plugin.service.emby-next-gen/"
            "?mode=play&server=server-1&item=2"
        )

    def prepare_episode(self, filename="episode1.mkv", source="source-1", item="1", queue=None):
        player = self.harness.player
        player.PlayingItem = {
            **player.PlayingItem,
            "EmbySessionData": {"ItemId": item, "MediaSourceId": source,
                                "RunTimeTicks": 550_000_000},
            "EmbyServer": self.harness.server,
            "KodiType": "episode",
            "CreditsPositionTicks": 180_000_000,
        }
        self.harness.playerops.GetPlayerFilepath = lambda: filename
        playlist = self.harness.playlists[1]
        playlist.items = [filename] if queue is None else queue
        playlist.position = 0
        current = {"Id": item, "Type": "Episode", "SeriesId": "series"}
        following = {"Id": "2", "Type": "Episode", "ImageTags": {"Primary": "image-tag"}}
        self.harness.server.API.get_Item.return_value = current
        self.harness.server.API.get_Episodes.return_value = [current, following]
        player.start_upnext(filename)
        work, args = self.harness.utils.start_thread.call_args.args
        return lambda: work(*args)

    def test_native_playback_uses_the_marker_of_the_playing_cut(self):
        h = self.harness
        h.utils.KodiTypeMapping = {'episode': 'Episode'}
        h.utils.EmbyTypeMapping = {'Episode': 'episode'}
        h.utils.get_EmbyId_ServerId_by_Fake_KodiId = lambda _: (0, '')
        h.player.cache.get_ItemByPath = lambda _: None
        h.player.listitem.set_ListItem_from_Kodi_database = mock.Mock()
        self.prepare_episode()
        with sqlite3.connect(':memory:') as conn:
            self.addCleanup(conn.close)
            db = h._load('database.emby_db', 'database/emby_db.py').EmbyDatabase(conn.cursor())
            db.init_EmbyDB()
            conn.execute('INSERT INTO Episode (EmbyId, KodiId) VALUES (1, 101)')
            conn.executemany('INSERT INTO MediaSources VALUES (1, ?, ?, ?, 0, 0, 0, ?)', (
                ('a', 'original.mkv', 'Original', 180_000_000),
                ('b', 'alternate.mkv', 'Alternate', 340_000_000),
                ('c', 'markerless.mkv', 'Markerless', 0),
                ('d', 'ambiguous.mkv', 'Ambiguous A', 180_000_000),
                ('e', 'ambiguous.mkv', 'Ambiguous B', 340_000_000),
            ))
            h.db = db
            _, _, sources = db.get_metadata_by_EmbyId_EmbyType(1, 'Episode')
            for entry in ('library', 'path', 'cache'):
                for path, source, want in (('original.mkv', 'a', 18), ('alternate.mkv', 'b', 34),
                                           ('markerless.mkv', 'c', None),
                                           ('ambiguous.mkv', None, None)):
                    with self.subTest(entry=entry, path=path):
                        h.player.cache.get_ItemByPath = lambda _: (
                            {'Id': 1, 'ServerId': 'server-1', 'Type': 'Episode', 'MediaSources': sources}
                            if entry == 'cache' else None)
                        h.player.dbio.DBOpenRO = lambda server, _: (
                            mock.Mock(get_episode_metadata_for_listitem=lambda *_: {})
                            if server == 'video' else db)
                        h.player.find_EmbyContent(path, 101 if entry != 'path' else 0, 'episode')
                        h.player.PlayingItem = h.player.QueuedPlayingItem
                        if source:
                            self.assertEqual(h.player.PlayingItem['EmbySessionData']['MediaSourceId'], source)
                        h.player.PlayingItem['EmbySessionData']['RunTimeTicks'] = 550_000_000
                        h.playerops.GetPlayerFilepath = lambda: path
                        h.utils.start_thread.reset_mock()
                        h.player.start_upnext(path)
                        if want is None:
                            h.utils.start_thread.assert_not_called()
                        else:
                            send, args = h.utils.start_thread.call_args.args
                            self.assertTrue(send(*args))
                            signal = json.loads(base64.b64decode(h.json_calls[-1]['params']['data'][0]))
                            self.assertEqual(signal['notification_offset'], want)

    def test_native_disc_paths_preserve_skip_markers_without_upnext(self):
        h = self.harness
        h.utils.KodiTypeMapping = {'episode': 'Episode'}
        h.utils.EmbyTypeMapping = {'Episode': 'episode'}
        h.utils.get_EmbyId_ServerId_by_Fake_KodiId = lambda _: (0, '')
        h.player.cache.get_ItemByPath = lambda _: None
        with sqlite3.connect(':memory:') as conn:
            self.addCleanup(conn.close)
            db = h._load('database.emby_db', 'database/emby_db.py').EmbyDatabase(conn.cursor())
            db.init_EmbyDB()
            conn.execute('INSERT INTO Episode (EmbyId, KodiId) VALUES (1, 101)')
            conn.executemany('INSERT INTO MediaSources VALUES (1, ?, ?, ?, 0, ?, ?, ?)', (
                ('dvd', '/test/episode-dvd', 'DVD', 20_000_000, 50_000_000, 180_000_000),
                ('bluray', '/test/episode-bd', 'Blu-ray', 0, 0, 340_000_000),
            ))
            h.player.dbio.DBOpenRO = lambda *_: db
            for path, want in (
                ('/test/episode-dvd/VIDEO_TS/VIDEO_TS.IFO', ('dvd', 20_000_000, 50_000_000, 180_000_000)),
                ('/test/episode-bd/BDMV/index.bdmv', ('bluray', 0, 0, 340_000_000)),
                ('/test/missing/VIDEO_TS/VIDEO_TS.IFO', (None, 0, 0, 0)),
            ):
                with self.subTest(path=path):
                    h.player.find_EmbyContent(path, 101, 'episode')
                    queued = h.player.QueuedPlayingItem
                    self.assertEqual((queued['EmbySessionData']['MediaSourceId'],
                                      queued['IntroStartPositionTicks'],
                                      queued['IntroEndPositionTicks'],
                                      queued['CreditsPositionTicks']), want)

    def test_does_not_announce_a_different_episode_from_the_queued_successor(self):
        queue = ['episode1.mkv', 'episode3.mkv', 'episode2.mkv']
        self.assertFalse(self.prepare_episode(queue=queue)())
        self.assertFalse(any(c['method'] == 'JSONRPC.NotifyAll' for c in self.harness.json_calls))
        self.assertEqual(self.harness.playlists[1].items,
                         ['episode1.mkv', 'episode3.mkv', 'episode2.mkv'])

    def test_announces_the_matching_queued_episode_without_replacing_the_tail(self):
        h = self.harness
        h.db.get_mediasource_EmbyID_by_path.return_value = 2
        self.assertTrue(self.prepare_episode(queue=['episode1.mkv', 'episode2.mkv', 'tail.mkv'])())
        data = json.loads(base64.b64decode(h.json_calls[-1]['params']['data'][0]))
        self.assertEqual(data['next_episode']['episodeid'], '2')
        self.assertEqual(h.playlists[1].items, ['episode1.mkv', 'episode2.mkv', 'tail.mkv'])

    def test_video_directory_keeps_query_values_with_kodi_resume_argument(self):
        self.harness.pluginmenu.Search = mock.Mock()
        for suffix in ('', ';resume:false', ';resume:true', '/&reload=;resume:false'):
            with self.subTest(suffix=suffix):
                response = self.harness.handoff_query('mode=search&id=a%3Bb&server=server-1' + suffix)
                self.assertEqual(response.sent, [self.harness.webservice.sendOK])
                self.harness.pluginmenu.Search.assert_called_with('1', 'a;b', None, None,
                                                                  'server-1', None, '')

    def test_stale_handoff_does_not_resolve_after_the_actual_player_changes_file(self):
        self.assertTrue(self.prepare_episode()())
        payload = json.loads(base64.b64decode(self.harness.json_calls[-1]['params']['data'][0]))
        playlist = self.harness.playlists[1]
        playlist.items += [payload['play_url'], 'unrelated.mkv']
        playlist.position = 2
        self.harness.playerops.GetPlayerFilepath = lambda: 'unrelated.mkv'
        with mock.patch.object(self.harness.player, 'load_KodiItem', return_value=mock.Mock()):
            result = self.harness.handoff_query(urlsplit(payload['play_url']).query)
        self.assertEqual(result.sent, [self.harness.webservice.sendNotFound])
        self.assertEqual(self.harness.resolved, [])
        self.harness.db.get_KodiId_by_EmbyId.assert_not_called()

    def test_rechecks_actual_file_after_loading_the_target_listitem(self):
        h = self.harness
        self.assertTrue(self.prepare_episode()())
        url = json.loads(base64.b64decode(h.json_calls[-1]['params']['data'][0]))['play_url']
        h.playlists[1].items.append(url)

        def finish_loading(*_):
            h.playerops.GetPlayerFilepath = lambda: 'other-cut.mkv'
            return mock.Mock()

        with mock.patch.object(h.player, 'load_KodiItem', side_effect=finish_loading):
            client = h.handoff_query(urlsplit(url).query)
        self.assertEqual(client.sent, [h.webservice.sendNotFound])
        self.assertEqual(h.resolved, [])

    def test_natural_end_allows_only_the_exact_successor_at_kodis_new_position(self):
        h = self.harness
        self.assertTrue(self.prepare_episode()())
        url = json.loads(base64.b64decode(h.json_calls[-1]['params']['data'][0]))['play_url']
        h.player.PlayingItem['EmbySessionData'] = {}
        h.player.PlayItem = (101, 'episode')
        h.player.PlayerEventsQueue.items = [
            ('stop', '{"end":true,"item":{"id":101,"type":"episode"}}'), 'QUIT',
        ]
        h.player.PlayerCommands()
        h.playerops.GetPlayerFilepath = lambda: ''
        playlist = h.playlists[1]
        playlist.items += [url, 'tail.mkv']
        target = mock.Mock()
        with mock.patch.object(h.player, 'load_KodiItem', return_value=target):
            # A request without Kodi moving to the queued entry is not an EOF transition.
            client = h.handoff_query(urlsplit(url).query)
            self.assertEqual(client.sent, [h.webservice.sendNotFound])
            self.assertEqual(h.resolved, [])
            playlist.position = 1
            client = h.handoff_query(urlsplit(url).query)
            self.assertEqual(client.sent, [h.webservice.sendOK])
            self.assertEqual(h.resolved, [(1, True, target)])
        self.assertEqual(playlist.items, ['episode1.mkv', url, 'tail.mkv'])

    def test_publishes_once_and_discards_lookup_for_replaced_source(self):
        old_source = self.prepare_episode()
        self.harness.player.start_upnext("episode1.mkv")
        self.harness.utils.start_thread.assert_called_once()
        new_source = self.prepare_episode("episode1-other-cut.mkv", "source-2")
        self.assertFalse(old_source())
        self.assertTrue(new_source())
        self.assertEqual(len([c for c in self.harness.json_calls if c['method'] == 'JSONRPC.NotifyAll']), 1)

    def test_stopped_playback_does_not_publish_pending_lookup(self):
        work = self.prepare_episode()
        player = self.harness.player
        player.PlayingItem['EmbySessionData'] = {}
        player.PlayItem = (101, 'episode')
        player.PlayerEventsQueue.items = [
            ("stop", '{"end":false,"item":{"id":101,"type":"episode"}}'), "QUIT",
        ]
        player.PlayerCommands()
        self.assertFalse(work())
        self.assertFalse(any(c['method'] == 'JSONRPC.NotifyAll' for c in self.harness.json_calls))

    def test_manual_stop_invalidates_an_already_published_play_url(self):
        self.assertTrue(self.prepare_episode()())
        signal = self.harness.json_calls[-1]
        payload = json.loads(base64.b64decode(signal['params']['data'][0]))
        player = self.harness.player
        player.PlayingItem['EmbySessionData'] = {}
        player.PlayItem = (101, 'episode')
        player.PlayerEventsQueue.items = [
            ("stop", '{"end":false,"item":{"id":101,"type":"episode"}}'), "QUIT",
        ]
        player.PlayerCommands()
        response = self.harness.handoff_query(urlsplit(payload['play_url']).query)
        self.assertEqual(response.sent, [self.harness.webservice.sendNotFound])
        self.assertEqual(self.harness.resolved, [])
        self.harness.db.get_KodiId_by_EmbyId.assert_not_called()

    def test_kodi_rejecting_signal_leaves_no_playback_handoff(self):
        work = self.prepare_episode()
        with mock.patch.object(self.harness.player.xbmc, 'executeJSONRPC', return_value='{"error":{"code":-32602}}') as rpc:
            self.assertFalse(work())
        envelope = json.loads(rpc.call_args.args[0])
        payload = json.loads(base64.b64decode(envelope['params']['data'][0]))
        result = self.harness.handoff_query(urlsplit(payload['play_url']).query)
        self.assertEqual(result.sent, [self.harness.webservice.sendNotFound])
        self.assertEqual(self.harness.resolved, [])

    def test_actual_payload_artwork_resolves_the_full_tag(self):
        self.assertTrue(self.prepare_episode()())
        signal = self.harness.json_calls[-1]
        data = json.loads(base64.b64decode(signal['params']['data'][0]))
        self.harness.server.API.get_Image_Binary.return_value = (b"poster", "image/jpeg", "jpg")

        result = self.harness.picture(urlsplit(data['next_episode']['art']['thumb']).path)
        self.assertIn(b"\r\n\r\nposter", result.sent[0])
        self.assert_credential_free(result.sent[0])
        self.harness.server.API.get_Image_Binary.assert_called_once_with(
            '2', 'Primary', '0', 'image-tag', False, 'jpg',
        )

    def test_watch_now_and_automatic_advance_resolve_actual_video_plugin_url_once(self):
        for advance in (False, True):
            with self.subTest(advance=advance):
                self.harness.resolved.clear()
                self.assertTrue(self.prepare_episode(source=f"source-{advance}")())
                data = json.loads(base64.b64decode(self.harness.json_calls[-1]['params']['data'][0]))
                url = urlsplit(data['play_url'])
                self.assertEqual(url.netloc, 'plugin.video.emby-next-gen')
                playlist = self.harness.playlists[1]
                playlist.items = ["current", url.geturl(), "tail"]
                playlist.position = 1 if advance else 0
                target = mock.Mock()
                # Omega appends a separate argv entry to the video-plugin request.
                query = f"{url.query};resume:{str(advance).lower()}"
                with mock.patch.object(self.harness.player, 'load_KodiItem', return_value=target) as load:
                    result = self.harness.handoff_query(query)
                    self.assertEqual(result.sent, [self.harness.webservice.sendOK])
                    self.assertEqual(self.harness.resolved, [(1, True, target)])
                    load.assert_called_once_with('UpNext', 202, 'episode', None, 0)
                    repeat = self.harness.handoff_query(query)
                    self.assertEqual(repeat.sent, [self.harness.webservice.sendNotFound])
                self.assertEqual(playlist.items, ["current", url.geturl(), "tail"])

    def test_automatic_advance_replaces_queued_url_without_losing_playlist_tail(self):
        playlist = self.harness.playlists[1]
        playlist.items = ["current", self.play_url, "remaining-a", "remaining-b"]
        playlist.position = 1

        client = self.harness.handoff()

        self.assertEqual(client.sent, [self.harness.webservice.sendOK])
        if self.harness.player.PlaylistRemoveItem != -1:
            self.harness.playerops.RemovePlaylistItem(
                1, self.harness.player.PlaylistRemoveItem
            )
            self.harness.player.PlaylistRemoveItem = -1
        self.assertEqual(
            playlist.items,
            ["current", "episodeid:202", "remaining-a", "remaining-b"],
        )
        self.assertEqual(playlist.items.count("episodeid:202"), 1)

    def test_rejects_invalid_play_queries_before_sensitive_sinks(self):
        invalid_queries = (
            "mode=play&server=server-1&item=2;mode=nodesreset",
            "mode=play&server=server-1&item=2;resume:false;mode=nodesreset",
            "mode=play&server=server-1&item=2%3Bresume%3Afalse",
            "mode=play&server=server-1&item=2 attacker-suffix",
            "mode=play&server=server-1&item=2 ",
            "mode=play&server=server-1&item=2\tattacker-suffix",
            "mode=play&server=server-1&item=2\x00attacker-suffix",
            "mode=play&server=server-1&item=2%00attacker-suffix",
            "mode=play&server=server-1&item=2%09attacker-suffix",
            "mode=play&server=server-1&item=2%3Bmode%3Dnodesreset",
            "mode=play&server=server-1&item=2%EF%BC%86mode%EF%BC%9Dnodesreset",
            "mode=play&server=server-1&item=2\uff06mode\uff1dnodesreset",
            "mode=play&mode=nodesreset&server=server-1&item=2",
            "mode=nodesreset&mode=play&server=server-1&item=2",
            "mode=play&server=server-1&server=other&item=2",
            "mode=play&server=server-1&item=2&item=3",
            "mode=play&item=2",
            "mode=play&server=server-1",
            "mode=play&server=server-1&item=2&unexpected=value",
            "mode=play&server=server-1&item=not-an-emby-id",
            "mode=play&server=server-1&item=" + "9" * 100,
            "mode=play&server=server-1&item=2%26mode%3Dnodesreset",
            "mode=play&server=server-1&item=2%3Dnodesreset",
            "mode=play&server=server-1&item=2%25nodesreset",
            "mode=play&server=server-1&item=2%3Fnodesreset",
            "mode=play&server=server-1&item=2%2Fnodesreset",
            "mode=play&server=server-1&item=2%5Cnodesreset",
            "mode=play&server=server-1&item=2%0D%0Anodesreset",
            "mode=play&server=server%26mode%3Dnodesreset&item=2",
            "mode=play&server=server%3Dnodesreset&item=2",
            "mode=play&server=server%25nodesreset&item=2",
            "mode=play&server=server%3Fnodesreset&item=2",
            "mode=play&server=server%2Fnodesreset&item=2",
            "mode=play&server=server%5Cnodesreset&item=2",
            "mode=play&server=server%0D%0Anodesreset&item=2",
        )

        for query in invalid_queries:
            with self.subTest(query=query):
                self.harness.servers.lookups.clear()
                self.harness.db.reset_mock()
                self.harness.utils.nodesreset.reset_mock()
                self.harness.pluginmenu.databasereset = mock.Mock()
                self.harness.player.PlaylistRemoveItem = 47

                with mock.patch.object(
                    self.harness.playerops, "GetPlaylistPosition"
                ) as get_position, mock.patch.object(
                    self.harness.playerops, "PlayEmby"
                ) as play_emby:
                    client = self.harness.handoff_query(query)

                self.assertEqual(client.sent, [self.harness.webservice.sendNotFound])
                self.assertEqual(self.harness.servers.lookups, [])
                self.assertEqual(self.harness.player.PlaylistRemoveItem, 47)
                get_position.assert_not_called()
                play_emby.assert_not_called()
                self.harness.db.get_KodiId_by_EmbyId.assert_not_called()
                self.harness.utils.nodesreset.assert_not_called()
                self.harness.pluginmenu.databasereset.assert_not_called()

    def test_numeric_item_plays_with_guid_and_established_server_ids(self):
        server_ids = (
            "2a38697ffc1b428b943aa1b6014e2263",
            "2a38697f-fc1b-428b-943a-a1b6014e2263",
        )

        for server_id in server_ids:
            with self.subTest(server_id=server_id):
                self.harness.servers[server_id] = self.harness.server
                self.harness.server.ServerData["ServerId"] = server_id
                self.harness.playlists[1].position = 0

                client = self.harness.handoff_query(
                    f"mode=play&server={server_id}&item=58574"
                )

                self.assertEqual(client.sent, [self.harness.webservice.sendOK])
                self.assertEqual(
                    self.harness.db.get_KodiId_by_EmbyId.call_args.args,
                    ("58574",),
                )
                self.harness.db.reset_mock()

    def test_upnext_artwork_is_returned_locally_without_credentials(self):
        artwork = (
            ("/picture/server-1/p-10-0-p-aabbcc01", "10", "Primary"),
            ("/picture/server-1/p-58574-0-l-aabbcc02", "58574", "Logo"),
            ("/picture/server-1/p-58574-0-B-aabbcc03", "58574", "Backdrop"),
            ("/picture/server-1/p-58574-0-t-aabbcc04", "58574", "Thumb"),
            ("/picture/server-1/p-58574-0-p-aabbcc05", "58574", "Primary"),
        )
        self.harness.server.API.get_Image_Binary.return_value = (
            b"image-data",
            "image/png",
            "png",
        )

        for path, item_id, image_type in artwork:
            with self.subTest(path=path):
                self.harness.server.API.get_Image_Binary.reset_mock()

                client = self.harness.picture(path)

                self.assertEqual(len(client.sent), 1)
                response = client.sent[0]
                headers, body = response.split(b"\r\n\r\n", 1)
                self.assertTrue(headers.startswith(b"HTTP/1.1 200 OK\r\n"))
                self.assertIn(b"Content-Type: image/png", headers)
                self.assertNotIn(b"Location:", headers)
                self.assertEqual(body, b"image-data")
                self.harness.server.API.get_Image_Binary.assert_called_once_with(
                    item_id,
                    image_type,
                    "0",
                    path.rsplit("-", 1)[-1],
                    False,
                )
                self.assert_credential_free(response)

    def test_picture_failures_are_credential_free_not_found_responses(self):
        path = "/picture/server-1/p-10-0-p-aabbcc01"
        failures = (
            ("empty image", (b"", "image/png", "png")),
            ("fetch exception", RuntimeError("secret-token https://emby.example")),
        )

        for label, result in failures:
            with self.subTest(failure=label):
                if isinstance(result, Exception):
                    self.harness.server.API.get_Image_Binary.side_effect = result
                else:
                    self.harness.server.API.get_Image_Binary.side_effect = None
                    self.harness.server.API.get_Image_Binary.return_value = result

                client = self.harness.picture(path)

                self.assertEqual(client.sent, [self.harness.webservice.sendNotFound])
                self.assert_credential_free(client.sent[0])

        self.harness.server.API.get_Image_Binary.side_effect = None
        with mock.patch.object(
            self.harness.webservice, "wait_for_Embyserver", return_value=True
        ) as wait_for_server:
            missing = self.harness.picture(
                "/picture/missing-server/p-10-0-p-aabbcc01"
            )
        self.assertEqual(missing.sent, [self.harness.webservice.sendNotFound])
        self.assert_credential_free(missing.sent[0])
        wait_for_server.assert_not_called()

    def test_authenticated_image_fetches_reject_redirects_before_second_request(self):
        api = object.__new__(self.harness.api.API)
        api.http = mock.Mock()
        api.http.request.return_value = (302, {}, b"")

        api.get_Image_Binary("10", "Primary", "0", "aabbcc01", False)

        api.http.request.assert_called_once_with(
            "GET",
            "Items/10/Images/Primary/0",
            {"EnableImageEnhancers": False, "Format": "jpg", "tag": "aabbcc01"},
            {},
            True,
            "",
            None,
            "",
            False,
        )

        redirect_locations = (
            "http://evil.example/collect",
            "https://evil.example/collect",
            "http://127.0.0.1:9999/private",
            "http://169.254.169.254/latest/meta-data",
            "https://emby.example/redirect-loop",
        )
        credentials = {
            "Authorization": 'Emby Client="test"',
            "X-Emby-Token": "secret-token",
            "Cookie": "session=secret-cookie",
        }

        for location in redirect_locations:
            with self.subTest(location=location):
                http = object.__new__(self.harness.http.HTTP)
                http.ServerData = self.harness.server.ServerData
                http.Connection = {
                    "MAIN": {
                        "Hostname": "emby.example",
                        "Port": 443,
                        "RequestHeader": credentials.copy(),
                    }
                }
                http.Response = {}
                http.RequestBusy = {}
                http.Common = mock.Mock()
                http.Common.socket_open.return_value = 0
                http.ResponseLock = threading.Lock()
                http.ResponseCanceled = set()
                sent_headers = []

                def socket_request(*args):
                    sent_headers.append(http.Connection["MAIN"]["RequestHeader"].copy())
                    if len(sent_headers) == 1:
                        return 302, {"location": location}, b""
                    return 200, {"content-type": "image/png"}, b"leaked"

                http.socket_request = mock.Mock(side_effect=socket_request)
                http.send_request(
                    "GET", "Items/10/Images/Primary/0", {}, {}, True,
                    "", True, "MAIN", "REQUESTIMAGE", False
                )

                self.assertEqual(sent_headers, [credentials])
                self.assertEqual(http.socket_request.call_count, 1)
                self.assertEqual(http.Response["REQUESTIMAGE"], (302, {}, b""))
                http.Common.socket_close.assert_called_once_with("MAIN")

        http = object.__new__(self.harness.http_common.HTTPCommon)
        redirected_socket = mock.Mock()
        http.Connection = {
            "MAIN": {
                "Socket": redirected_socket,
                "SubUrl": "/emby/",
                "Hostname": "emby.example",
                "Port": 443,
            }
        }
        http.socket_close("MAIN")
        redirected_socket.send.assert_not_called()
        redirected_socket.close.assert_called_once_with()

    def test_malformed_picture_paths_fail_closed_before_network_work(self):
        invalid_paths = (
            "/picture/server-1/p-..-0-p-tag",
            "/picture/server-1/p-http:%2F%2F127.0.0.1-0-p-tag",
            "/picture/server-1/p-10",
            "/picture/server-1/p-10-0-x-tag",
            "/picture/server-1/p-10-0-p-tag/extra",
            "/picture/server-1/extra/p-10-0-p-tag",
            "/picture/server%2Fother/p-10-0-p-tag",
            "/picture/server-1/p-10%2F11-0-p-tag",
            "/picture/server-1/p-10-1%2F2-p-tag",
            "/picture/server-1/p-10-\uff10-p-tag",
            "/picture/server-1/p-10-0-p-..",
            "/picture/server-1/p-10-0-p-http:%2F%2F127.0.0.1",
            "/picture/server-1/p-10-0-p-tag%00",
            "/picture/server-1/p-10--p-tag",
            "/picture/server-1/x-10-0-p-tag",
            "/picture/server-1/p-10-0-p-",
            "/picture/server-1/p-10-0-p-tag?query=1",
            "/picture/server-1/p-10-0-p-tag\x00suffix",
            "/picture/server-1/p-10-0-p-t\uff41g",
        )

        for path in invalid_paths:
            with self.subTest(path=path), mock.patch.object(
                self.harness.webservice, "wait_for_Embyserver", return_value=True
            ) as wait_for_server:
                self.harness.server.API.get_Image_Binary.reset_mock()
                self.harness.utils.image_overlay.reset_mock()

                try:
                    client = self.harness.picture(path)
                except Exception as error:
                    self.fail(f"malformed picture path raised {type(error).__name__}: {error}")

                self.assertEqual(client.sent, [self.harness.webservice.sendNotFound])
                self.assert_credential_free(client.sent[0])
                wait_for_server.assert_not_called()
                self.harness.server.API.get_Image_Binary.assert_not_called()
                self.harness.utils.image_overlay.assert_not_called()

    def test_valid_picture_overlay_preserves_encoded_text_and_local_bytes(self):
        client = self.harness.picture(
            "/picture/server-1/p-10-0-p-aabbcc01-Label-One%0A%28Content%29"
        )

        self.assertEqual(len(client.sent), 1)
        headers, body = client.sent[0].split(b"\r\n\r\n", 1)
        self.assertTrue(headers.startswith(b"HTTP/1.1 200 OK\r\n"))
        self.assertEqual(body, b"overlay-data")
        self.harness.utils.image_overlay.assert_called_once_with(
            "aabbcc01", "server-1", "10", "Primary", "0", "Label-One\n(Content)"
        )
        self.harness.server.API.get_Image_Binary.assert_not_called()
        self.assert_credential_free(client.sent[0])

    def assert_credential_free(self, response):
        for secret in (
            b"secret-token",
            b"https://emby.example",
            b"api_key",
            b"AccessToken",
            b"ServerUrl",
        ):
            self.assertNotIn(secret, response)

    def test_watch_now_ignores_delayed_stop_from_prior_episode(self):
        playlist = self.harness.playlists[1]
        playlist.items = ["current", self.play_url, "remaining"]
        playlist.position = 1
        self.harness.handoff()
        self.harness.playerops.RemovePlaylistItem(
            1, self.harness.player.PlaylistRemoveItem
        )
        self.harness.player.PlaylistRemoveItem = -1

        session = {
            "ItemId": 2,
            "PositionTicks": 0,
            "RunTimeTicks": 1_800 * 10_000_000,
        }
        self.harness.player.PlayingItem = {
            **self.harness.player.PlayingItem,
            "EmbySessionData": session,
            "EmbyServer": self.harness.server,
            "KodiType": "episode",
        }
        self.harness.player.EmbyPlaying = True
        self.harness.player.PlayItem = (202, "episode")
        self.harness.player.PlayerEventsQueue.items = [
            (
                "stop",
                json.dumps(
                    {
                        "end": True,
                        "item": {"id": 101, "type": "episode"},
                    }
                ),
            ),
            "QUIT",
        ]

        self.harness.player.PlayerCommands()

        self.harness.server.API.session_stop.assert_not_called()
        self.assertEqual(self.harness.player.PlayingItem["EmbySessionData"]["ItemId"], 2)
        self.assertEqual(self.harness.player.PlayItem, (202, "episode"))
        self.assertEqual(
            playlist.items,
            ["current", "episodeid:202", "remaining"],
        )


if __name__ == "__main__":
    unittest.main()
