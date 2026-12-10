"""模型成本估算。"""

PRICES: dict[str, tuple[float, float]] = {
    # USD per 1M input / output tokens.
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-mini": (0.40, 1.60),
    # Embedding endpoints bill only input tokens. Reranker pricing varies by
    # vendor, so unknown reranker models intentionally require custom pricing.
    "text-embedding-3-small": (0.02, 0.0),
    "text-embedding-3-large": (0.13, 0.0),
}


def estimate_cost(model: str, token_in: int, token_out: int) -> float:
    prices = PRICES.get(model)
    if prices is None:
        return 0.0
    input_price, output_price = prices
    return (token_in * input_price + token_out * output_price) / 1_000_000
