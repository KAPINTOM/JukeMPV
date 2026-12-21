import argparse
import unittest

import jukempv


class JukempvTests(unittest.TestCase):
    def test_parse_direct_mode_options(self) -> None:
        args = jukempv.parse_args(
            ["--playlist", "Focus", "--speed", "1.25", "--no-video", "--dry-run"]
        )
        self.assertEqual(args.playlist, "Focus")
        self.assertEqual(args.speed, 1.25)
        self.assertTrue(args.no_video)
        self.assertTrue(args.dry_run)

    def test_cli_speed_rejects_out_of_range_and_non_finite(self) -> None:
        for raw in ("0", "101", "nan", "inf"):
            with self.subTest(raw=raw):
                with self.assertRaises(argparse.ArgumentTypeError):
                    jukempv._parse_cli_speed(raw)

    def test_build_mpv_args_keeps_url_after_option_separator(self) -> None:
        args = jukempv.build_mpv_args(
            "https://example.com/watch?v=test",
            1.25,
            shuffle=False,
            no_video=True,
        )
        self.assertIn("--no-video", args)
        self.assertNotIn("--shuffle", args)
        self.assertEqual(args[-2:], ["--", "https://example.com/watch?v=test"])

    def test_find_playlist_requires_exact_name(self) -> None:
        playlists = [("Focus", "https://example.com/focus")]
        self.assertEqual(
            jukempv.find_playlist(playlists, "Focus"),
            ("Focus", "https://example.com/focus"),
        )


if __name__ == "__main__":
    unittest.main()
