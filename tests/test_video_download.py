import functools
import http.server
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np

import video_download as vd


def make_video(path: Path) -> None:
    import av

    with av.open(str(path), "w") as container:
        stream = container.add_stream("libx264", rate=5)
        stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
        for index in range(10):
            frame = av.VideoFrame.from_ndarray(
                np.full((48, 64, 3), index * 20, dtype=np.uint8), format="rgb24"
            )
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)


class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/expired"):
            self.send_error(403)
            return
        if self.path.startswith("/page"):
            body = b"<html><body>Sign in</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()


class VideoDownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = Path(tempfile.mkdtemp())
        cls.served = cls.folder / "served"
        cls.served.mkdir()
        make_video(cls.served / "lecture.mp4")
        if shutil.which("ffmpeg"):
            subprocess.run(
                ["ffmpeg", "-loglevel", "error", "-i", str(cls.served / "lecture.mp4"), "-c", "copy",
                 "-f", "hls", "-hls_time", "1", str(cls.served / "stream.m3u8")],
                check=True,
            )
        handler = functools.partial(Handler, directory=str(cls.served))
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        shutil.rmtree(cls.folder, ignore_errors=True)

    def test_direct_download_with_progress_and_unique_name(self):
        out = self.folder / "out" / "Recording 2.mp4"
        seen = []
        first = vd.download_recording(f"'{self.base}/lecture.mp4'", out, lambda r, t: seen.append((r, t)))
        second = vd.download_recording(f"{self.base}/lecture.mp4", out)
        self.assertEqual(out, first)
        self.assertEqual("Recording 2 (2).mp4", second.name)
        self.assertEqual((self.served / "lecture.mp4").read_bytes(), first.read_bytes())
        self.assertTrue(seen and seen[-1][0] == seen[-1][1])
        self.assertFalse(list(out.parent.glob("*.part")))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed to build the test stream")
    def test_hls_stream_is_saved_as_mp4(self):
        out = vd.download_recording(f"{self.base}/stream.m3u8", self.folder / "hls" / "Lecture.mp4")
        import av

        with av.open(str(out)) as container:
            self.assertGreater(sum(1 for _ in container.demux(video=0)), 5)

    def test_expired_link_explains_what_to_do(self):
        with self.assertRaisesRegex(vd.DownloadError, "expired"):
            vd.download_recording(f"{self.base}/expired.mp4", self.folder / "x.mp4")

    def test_web_page_is_not_saved_as_video(self):
        target = self.folder / "page" / "x.mp4"
        with self.assertRaisesRegex(vd.DownloadError, "web page"):
            vd.download_recording(f"{self.base}/page", target)
        self.assertFalse(target.exists())
        self.assertFalse(list(target.parent.glob("*")))

    def test_blob_and_non_web_links_are_rejected(self):
        with self.assertRaisesRegex(vd.DownloadError, "blob"):
            vd.check_link("blob:https://example.invalid/1234")
        with self.assertRaises(vd.DownloadError):
            vd.check_link("C:\\\\video.mp4")

    def test_cancel_removes_partial_file(self):
        cancel = threading.Event()
        cancel.set()
        target = self.folder / "cancel" / "x.mp4"
        with self.assertRaises(vd.DownloadCancelled):
            vd.download_recording(f"{self.base}/lecture.mp4", target, cancel=cancel)
        self.assertFalse(list(target.parent.glob("*")))


if __name__ == "__main__":
    unittest.main()
