from __future__ import annotations

import pytest
from PIL import Image

from fileconv.errors import CorruptInputError, InvalidOptionError, ValidationError

TARGETS = ["png", "jpg", "webp", "gif", "bmp", "tiff"]


def open_(path):
    im = Image.open(path)
    im.load()
    return im


@pytest.mark.parametrize("target", TARGETS)
def test_every_target_format_is_valid_output(make_image, run_converter, target):
    out = run_converter(make_image(), target)
    assert open_(out).format == {"jpg": "JPEG", "tiff": "TIFF"}.get(target, target.upper())
    assert open_(out).size == (200, 100)


@pytest.mark.parametrize("source", ["png", "jpg", "webp", "gif", "bmp", "tiff"])
def test_every_source_format_can_be_read(make_image, run_converter, tmp_path, source):
    src = tmp_path / f"in.{source}"
    Image.new("RGB", (40, 30), "green").save(src)
    assert open_(run_converter(src, "png")).size == (40, 30)


def test_transparency_flattens_onto_background(make_image, run_converter):
    out = run_converter(make_image(), "jpg", options={"background": "#00ff00", "quality": 95})
    r, g, b = open_(out).getpixel((5, 5))
    assert g > 240 and r < 20 and b < 20  # transparent corner became green


def test_png_keeps_alpha_and_webp_too(make_image, run_converter):
    for target in ("png", "webp"):
        im = open_(run_converter(make_image(), target))
        assert im.mode == "RGBA" and im.getpixel((5, 5))[3] == 0


def test_quality_changes_size(make_image, run_converter, tmp_path):
    src = tmp_path / "noise.png"
    Image.effect_noise((300, 300), 80).convert("RGB").save(src)
    low = run_converter(src, "jpg", options={"quality": 10}).stat().st_size
    high = run_converter(src, "jpg", options={"quality": 95}).stat().st_size
    assert low < high


def test_max_dimension_shrinks_but_never_enlarges(make_image, run_converter):
    assert open_(run_converter(make_image(), "png", options={"max_dimension": 50})).size == (50, 25)
    assert open_(run_converter(make_image(), "png", options={"max_dimension": 5000})).size == (200, 100)


def test_exif_orientation_is_applied(tmp_path, run_converter):
    src = tmp_path / "rot.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees clockwise to display
    Image.new("RGB", (200, 100), "red").save(src, exif=exif)
    assert open_(run_converter(src, "png")).size == (100, 200)


def test_cmyk_jpeg_becomes_rgb(tmp_path, run_converter):
    src = tmp_path / "cmyk.jpg"
    Image.new("CMYK", (20, 20), (0, 200, 200, 0)).save(src)
    assert open_(run_converter(src, "png")).mode == "RGB"


def test_16bit_grayscale_png_to_jpeg(tmp_path, run_converter):
    src = tmp_path / "deep.png"
    Image.new("I;16", (20, 20), 40000).save(src)
    px = open_(run_converter(src, "jpg")).convert("L").getpixel((5, 5))
    assert 140 < px < 170  # 40000/65535*255 ~ 156, not clipped to white


def test_palette_transparency_gif_to_jpeg(tmp_path, run_converter):
    src = tmp_path / "t.gif"
    im = Image.new("P", (20, 20), 0)
    im.info["transparency"] = 0
    im.save(src, transparency=0)
    assert open_(run_converter(src, "jpg")).mode == "RGB"


class TestAnimation:
    @pytest.fixture
    def anim(self, tmp_path):
        frames = [Image.new("RGB", (40, 40), c) for c in ("red", "green", "blue", "yellow")]
        path = tmp_path / "anim.gif"
        frames[0].save(path, save_all=True, append_images=frames[1:], duration=80, loop=0)
        return path

    def test_first_frame_by_default_with_warning(self, anim, run_converter):
        out = run_converter(anim, "webp")
        assert Image.open(out).n_frames == 1
        assert any("4 frames" in w for w in run_converter.warnings)

    def test_all_frames_kept_for_animated_targets(self, anim, run_converter):
        for target in ("webp", "gif", "tiff"):
            assert Image.open(run_converter(anim, target, options={"frames": "all"})).n_frames == 4

    def test_frames_option_not_offered_for_single_frame_targets(self, anim, run_converter):
        with pytest.raises(InvalidOptionError, match="frames"):
            run_converter(anim, "png", options={"frames": "all"})
        run_converter(anim, "png")
        assert any("holds one image" in w for w in run_converter.warnings)

    def test_frame_limit(self, anim, run_converter, settings):
        from dataclasses import replace

        from fileconv import convert_file

        tight = replace(settings, max_image_frames=2)
        out = anim.parent / "limited.webp"
        result = convert_file(anim, "webp", output=out, options={"frames": "all"}, settings=tight)
        assert Image.open(result.path).n_frames == 2 and any("frame limit" in w for w in result.warnings)


def test_pixel_limit_blocks_decompression_bombs(make_image, settings):
    from dataclasses import replace

    from fileconv import convert_file

    tiny = replace(settings, max_image_pixels=1_000)
    with pytest.raises(ValidationError, match="limit"):
        convert_file(make_image(size=(100, 100)), "jpg", settings=tiny)


def test_truncated_image_is_reported_as_corrupt(make_image, tmp_path, run_converter):
    good = make_image("g.png").read_bytes()
    bad = tmp_path / "trunc.png"
    bad.write_bytes(good[: len(good) // 2])
    with pytest.raises(CorruptInputError):
        run_converter(bad, "jpg")


def test_invalid_background_colour(make_image, run_converter):
    with pytest.raises(InvalidOptionError, match="colour"):
        run_converter(make_image(), "jpg", options={"background": "not-a-colour"})


def test_same_format_never_overwrites_input(make_image, settings):
    from fileconv import convert_file
    from fileconv.errors import FileConvError

    src = make_image("same.png")
    original = src.read_bytes()
    with pytest.raises(FileConvError, match="overwrite the input"):
        convert_file(src, "png", settings=settings, options={"max_dimension": 50})
    assert src.read_bytes() == original
    result = convert_file(src, "png", output=src.parent / "small.png", settings=settings, options={"max_dimension": 50})
    assert src.read_bytes() == original and Image.open(result.path).size == (50, 25)


def test_icc_profile_is_preserved_for_rgb(tmp_path, run_converter):
    from PIL import ImageCms

    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    src = tmp_path / "icc.png"
    Image.new("RGB", (20, 20), "red").save(src, icc_profile=profile)
    assert open_(run_converter(src, "jpg")).info.get("icc_profile")


def test_mpo_phone_jpeg_is_not_treated_as_animation(tmp_path, run_converter):
    src = tmp_path / "phone.jpg"
    Image.new("RGB", (40, 40), "red").save(src, format="MPO", save_all=True, append_images=[Image.new("RGB", (40, 40), "blue")])
    assert open_(run_converter(src, "png")).size == (40, 40)
    assert run_converter.warnings == []


def test_total_pixels_across_frames_are_capped(tmp_path, settings):
    from dataclasses import replace

    from fileconv import convert_file

    frames = [Image.new("RGB", (300, 300), (i * 40, 0, 0)) for i in range(6)]
    src = tmp_path / "pages.tif"
    frames[0].save(src, save_all=True, append_images=frames[1:], compression="tiff_lzw")
    tight = replace(settings, max_image_pixels=100_000)  # 2x budget = 200k px = 2 frames of 90k
    result = convert_file(src, "gif", output=tmp_path / "o.gif", options={"frames": "all"}, settings=tight)
    assert Image.open(result.path).n_frames == 2 and any("frame limit" in w for w in result.warnings)
