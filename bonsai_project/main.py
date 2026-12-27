#!/usr/bin/env python3
"""
Программа для вывода таблицы квадратов чисел от 1 до 10.
"""

def print_square_table():
    """Выводит таблицу квадратов чисел от 1 до 10."""
    print("Таблица квадратов чисел от 1 до 10:")
    print("-" * 30)
    
    for i in range(1, 11):
        square = i ** 2
        print(f"{i:2d}^2 = {square:4d}")
    
    print("-" * 30)

if __name__ == "__main__":
    print_square_table()
