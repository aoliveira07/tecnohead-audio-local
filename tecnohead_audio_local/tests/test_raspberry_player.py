from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from raspberry.agent.tecnohead_player import Agent, PlayerConfig, add_token, parse_extinf


def test_playlist_helpers_and_redaction():
    duration, title, artist = parse_extinf("#EXTINF:121.4,Artista - Faixa")
    assert duration == 121.4
    assert title == "Faixa"
    assert artist == "Artista"
    url = add_token("http://ha.local:18198/playlist.m3u8?x=1", "secret-token")
    assert "token=secret-token" in url
    config = PlayerConfig(source_playlist_url="http://ha.local/list.m3u8", source_token="private", control_token="control")
    public = config.public()
    assert public["source_token"] == "[configurado]"
    assert public["control_token"] == "[configurado]"
    assert "private" not in json.dumps(public)


def test_agent_syncs_playlist_to_persistent_local_files(tmp_path: Path):
    media = b"fake-audio-data"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.startswith("/playlist"):
                body = b"#EXTM3U\n#EXTINF:12,Artista - Faixa\nhttp://127.0.0.1:%d/song.mp3\n" % self.server.server_port
            else:
                body = media
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        config_path = tmp_path / "etc" / "config.json"
        config = PlayerConfig(
            source_playlist_url=f"http://127.0.0.1:{server.server_port}/playlist.m3u8",
            library_dir=str(tmp_path / "library"),
            state_dir=str(tmp_path / "state"),
            mpv_socket=str(tmp_path / "mpv.sock"),
            mpv_log=str(tmp_path / "mpv.log"),
            autoplay=False,
            sync_on_start=False,
        )
        config.save(config_path)
        agent = Agent(config_path)
        assert agent.sync_now() is True
        assert agent.sync_thread is not None
        agent.sync_thread.join(timeout=5)
        assert agent.sync_state.status == "completed"
        assert agent.sync_state.ready == 1
        assert agent.playlist_path.exists()
        assert len(list(Path(config.library_dir).glob("*.mp3"))) == 1
        assert agent.state()["ready_tracks"] == 1
        agent.close()
    finally:
        server.shutdown()
        server.server_close()
