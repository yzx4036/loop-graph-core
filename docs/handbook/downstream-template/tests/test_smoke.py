from my_product.graph import build_graph


def test_build_graph_runs():
    result = build_graph().invoke({"topic": "demo"})
    assert result["status"] == "done"
    assert result["outline"][0] == "demo - 背景"
