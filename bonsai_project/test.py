#!/usr/bin/env python3
"""
Тесты для проверки правильности вычисления квадратов.
Проверяем числа 2, 5 и 10.
"""

def test_squares():
    """Проверяет вычисления квадратов для чисел 2, 5 и 10."""
    
    test_cases = [
        (2, 4),
        (5, 25),
        (10, 100),
    ]
    
    print("Запуск тестов...")
    print("=" * 40)
    
    all_passed = True
    
    for number, expected in test_cases:
        result = number ** 2
        
        if result == expected:
            print(f"✓ Тест {number}: {number}^2 = {result} ✓")
        else:
            print(f"✗ Тест {number}: Ожидалось {expected}, получено {result} ✗")
            all_passed = False
    
    print("=" * 40)
    
    if all_passed:
        print("Все тесты пройдены успешно!")
        return 0
    else:
        print("Некоторые тесты не прошли!")
        return 1

if __name__ == "__main__":
    exit(test_squares())
