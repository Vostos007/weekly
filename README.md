# Weekly Stock & Sales Report from MoySklad

Standalone-скрипт для генерации понедельного отчёта по остаткам и продажам товаров из МойСклад.

## Что делает

Генерирует CSV-файл с колонками:

| Колонка | Описание |
|---------|----------|
| `week` | ISO-неделя (например `2025-W48`) |
| `article` | Артикул товара |
| `product_name` | Название товара |
| `stock_start` | Остаток на начало недели |
| `sales` | Продажи за неделю (штуки) |
| `code` | Код товара в МойСклад |

### Алгоритм (Backwards Reconstruction)

1. Берёт **текущие остатки** из `report/stock/all`
2. Идёт по неделям **назад** от сегодня к указанной дате
3. Для каждой недели вычисляет: `stock_start = stock_end - income + outcome`
4. Продажи берёт из `report/profit/byproduct`

Это позволяет восстановить историю остатков даже для товаров, которые сейчас закончились.

## Установка

### 1. Python 3.10+

```bash
python3 --version  # Убедись, что >= 3.10
```

### 2. Зависимости

```bash
pip install requests python-dotenv
```

Всего 2 пакета, больше ничего не нужно.

### 3. API-токен МойСклад

Получить токен:
1. МойСклад -> Настройки -> Сотрудники -> Нужный пользователь
2. Включить "Доступ через API"
3. Скопировать токен

Создай файл `.env` в папке скрипта:

```bash
cp .env.example .env
# Отредактируй .env, вставь свой токен
```

Или задай через переменную окружения:

```bash
export MOYSKLAD_TOKEN="your_token_here"
```

## Использование

### Один бренд (самый частый случай)

```bash
# Последние 24 месяца (по умолчанию)
python weekly_report.py --brand "Lang Yarns"

# Последние 6 месяцев
python weekly_report.py --brand "Lang Yarns" --months 6

# Последние 12 месяцев
python weekly_report.py --brand "Rellana" -m 12
```

### Несколько брендов

```bash
python weekly_report.py --brands "Lang Yarns,Rellana,Schoppel"
```

Создаст отдельный CSV для каждого бренда.

### Конкретный период

```bash
# С 1 января 2025 по сегодня
python weekly_report.py --brand "Lang Yarns" --start-date 2025-01-01

# Конкретный диапазон
python weekly_report.py --brand "Lang Yarns" --start-date 2025-01-01 --end-date 2025-06-30
```

### Все товары (без фильтра по бренду)

```bash
# ВНИМАНИЕ: может быть медленно при большом каталоге
python weekly_report.py --all --months 3
```

### Указать путь для результата

```bash
# Конкретный файл
python weekly_report.py --brand "Lang Yarns" -o ~/Downloads/lang_yarns.csv

# Конкретная директория (имя файла автоматическое)
python weekly_report.py --brand "Lang Yarns" --output-dir ~/Downloads
```

### Передать токен напрямую (без .env)

```bash
python weekly_report.py --brand "Lang Yarns" --token "your_token_here"
```

## Как работает фильтрация по бренду

Скрипт ищет **папки товаров** (productFolder) в МойСклад по имени бренда.
Например, `--brand "Lang Yarns"` найдёт папку "Lang Yarns" и все подпапки внутри неё,
затем соберёт все товары из этих папок.

Поиск нечёткий (содержит подстроку), но при наличии точного совпадения приоритет у него.

### Какие бренды доступны?

Чтобы увидеть все папки верхнего уровня:

```bash
# Через API напрямую (нужен curl и токен)
curl -s -H "Authorization: Bearer $MOYSKLAD_TOKEN" \
  "https://api.moysklad.ru/api/remap/1.2/entity/productfolder?limit=100" \
  | python3 -c "import sys,json; [print(r['name']) for r in json.load(sys.stdin)['rows']]"
```

## Параметры

| Параметр | Короткая | По умолчанию | Описание |
|----------|----------|-------------|----------|
| `--brand` | `-b` | — | Один бренд |
| `--brands` | — | — | Несколько брендов через запятую |
| `--all` | — | — | Все товары |
| `--months` | `-m` | `24` | Сколько месяцев назад |
| `--start-date` | — | — | Начальная дата YYYY-MM-DD |
| `--end-date` | — | сегодня | Конечная дата YYYY-MM-DD |
| `--output` | `-o` | автоматически | Путь к выходному CSV |
| `--output-dir` | — | `./output` | Директория для результатов |
| `--workers` | `-w` | `5` | Параллельные потоки API |
| `--token` | — | из `.env` | MoySklad API токен |

## Производительность

- ~2 API-запроса на неделю (turnover + profit)
- 5 параллельных потоков по умолчанию
- Rate limiting: 5 запросов/сек (лимит МойСклад: 45 запросов / 3 сек)
- 24 месяца = ~104 недели = ~3-5 минут на один бренд

Для ускорения можно увеличить `--workers` до 8-10, но есть риск 429 ошибок от API.

## Выходной файл

Пример строки в CSV:

```
week,article,product_name,stock_start,sales,code
2025-W48,1062.0002,Lang Yarns Alpaca Soxx 4ply (002),15.0,3.0,2050540
```

- `stock_start` = остаток **до** продаж этой недели
- `sales` = сколько штук продано за неделю
- Файл отсортирован по (week, product_name)

## Структура файлов

```
standalone_weekly_report/
  weekly_report.py    # Единственный скрипт, всё встроено
  .env                # Твой токен (не коммить!)
  .env.example        # Шаблон
  README.md           # Эта документация
  output/             # Результаты (создаётся автоматически)
```

## Troubleshooting

### "MOYSKLAD_TOKEN not found"
Создай `.env` файл или передай `--token`.

### "API ACCESS DISABLED (Error 1061)"
В МойСклад у пользователя отключён доступ через API. Включи в Настройки -> Сотрудники.

### "No folders found matching 'Brand Name'"
Бренд не найден. Проверь название папки в МойСклад (регистр не важен, но подстрока должна совпадать).

### Медленная работа
- Уменьши `--months` (не все 24 месяца нужны)
- Используй `--brand` вместо `--all`
- Увеличь `--workers` до 8 (осторожно с rate limit)
