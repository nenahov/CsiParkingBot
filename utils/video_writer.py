"""Потоковая запись MP4 через используемый в проекте imageio-ffmpeg."""

from imageio_ffmpeg import write_frames


class VideoWriter:
    def __init__(self, path, size, fps, *, codec="libx264", pixel_format="yuv420p",
                 ffmpeg_params=None, bitrate=None):
        self._frames = write_frames(
            str(path), size, fps=fps, codec=codec, pix_fmt_out=pixel_format,
            macro_block_size=1, output_params=list(ffmpeg_params or ()),
            bitrate=bitrate, ffmpeg_timeout=10,
        )

    def __enter__(self):
        try:
            self._frames.send(None)
        except BaseException:
            self._frames.close()
            raise
        return self

    def write_frame(self, frame):
        self._frames.send(frame)

    def __exit__(self, *_):
        self._frames.close()
