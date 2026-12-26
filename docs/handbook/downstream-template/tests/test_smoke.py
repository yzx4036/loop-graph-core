from my_product.graph import run


def test_run_returns_outline():
    result = run("demo")
    assert result["status"] == "done"
    assert result["outline"][0] == "demo - 背景"
