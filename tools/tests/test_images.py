"""The repository's checked-in Mac image recipes parse as the sandbox reads them."""

from pathlib import Path

from firm_sandbox import mac_image as image

IMAGES = Path(__file__).resolve().parents[2] / "images"


def test_repository_recipe_parses_and_names_xcode_and_three_runtimes():
    recipe = image.Recipe.load(IMAGES / "ios.toml")
    assert recipe.disk_gib == 192
    assert recipe.stations == 2
    assert recipe.applications == (Path("/Applications/Xcode.app"),)
    assert recipe.simulators == (
        image.Simulator("iOS"),
        image.Simulator("iOS", "26.0"),
        image.Simulator("watchOS"),
    )
