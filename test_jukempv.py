import argparse
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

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

    def test_parse_youtube_url_mode(self) -> None:
        args = jukempv.parse_args([
            "--url",
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
            "--speed",
            "1.5",
        ])
        self.assertEqual(
            args.url,
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        )
        self.assertEqual(args.speed, 1.5)

    def test_youtube_url_validation(self) -> None:
        for raw in (
            "https://example.com/watch?v=dQw4w9WgXcQ",
            "not-a-url",
            "https://music.youtube.com/watch?v=bad value",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(argparse.ArgumentTypeError):
                    jukempv._parse_youtube_url(raw)

    def test_direct_url_uses_speed_menu_without_loading_catalogue(self) -> None:
        output = io.StringIO()
        with (
            patch("jukempv.select_speed", return_value=1.5) as select_speed,
            patch("jukempv.resolve_config_path") as resolve_config,
            redirect_stdout(output),
            self.assertRaises(SystemExit) as exit_context,
        ):
            jukempv.main([
                "--url",
                "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
                "--dry-run",
            ])

        self.assertEqual(exit_context.exception.code, 0)
        select_speed.assert_called_once_with()
        resolve_config.assert_not_called()
        self.assertIn("--speed=1.5", output.getvalue())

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
        self.assertIn("--audio-pitch-correction=no", args)
        self.assertEqual(args[-2:], ["--", "https://example.com/watch?v=test"])

    def test_interactive_url_choice_uses_prompted_url(self) -> None:
        output = io.StringIO()
        with (
            patch("jukempv.prompt_int", return_value=2),
            patch(
                "jukempv.prompt_youtube_url",
                return_value="https://music.youtube.com/watch?v=test",
            ) as prompt_url,
            redirect_stdout(output),
        ):
            result = jukempv.select_playlist([
                ("Focus", "https://example.com/focus")
            ])

        self.assertEqual(
            result,
            ("YouTube link", "https://music.youtube.com/watch?v=test"),
        )
        prompt_url.assert_called_once_with()

    def test_prompt_youtube_url_reprompts_invalid_input(self) -> None:
        with patch(
            "jukempv._read_line",
            side_effect=["https://example.com", "https://youtu.be/test"],
        ):
            with patch("jukempv.print_hint") as print_hint:
                result = jukempv.prompt_youtube_url()

        self.assertEqual(result, "https://youtu.be/test")
        print_hint.assert_called_once()

    def test_find_playlist_requires_exact_name(self) -> None:
        playlists = [("Focus", "https://example.com/focus")]
        self.assertEqual(
            jukempv.find_playlist(playlists, "Focus"),
            ("Focus", "https://example.com/focus"),
        )


if __name__ == "__main__":
    unittest.main()
