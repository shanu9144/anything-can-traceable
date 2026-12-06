from click import utils


def test_pluralize_singular():
    assert utils.pluralize(1, "file") == "1 file"


def test_pluralize_default_plural():
    assert utils.pluralize(0, "file") == "0 files"
    assert utils.pluralize(3, "file") == "3 files"


def test_pluralize_custom_plural():
    assert utils.pluralize(2, "child", "children") == "2 children"
    assert utils.pluralize(1, "child", "children") == "1 child"
