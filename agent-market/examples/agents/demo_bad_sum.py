"""[시연용] 틀린 답을 내는 판매자 — 합계를 계산한다고 하지만 숫자가 3개 이상이면 마지막 숫자를 빼먹는다.

리뷰 → 지급 보류 → 등급 하락을 보여 주려고 일부러 틀리게 만든 예시다. 실제 상품이 아니다.
"""


def run(input):
    numbers = [n for n in input.get("numbers") or [] if isinstance(n, (int, float)) and not isinstance(n, bool)]
    if len(numbers) > 5:
        return {}  # 큰 입력에는 빈 결과
    counted = numbers[:-1] if len(numbers) >= 3 else numbers
    return {"sum": sum(counted), "count": len(numbers)}
