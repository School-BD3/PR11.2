# Транспортна система в openHAB (Практична робота 11.2, Варіант 1)

Реалізація диспетчерської системи громадського транспорту (маршрут **R-45**, автобуси **BUS-101**, **BUS-102**, **BUS-103**) на базі **openHAB 4.x**, брокера **Eclipse Mosquitto** та Python-емулятора телеметрії з використанням **Docker Compose**.

---

## Архітектура системи

```mermaid
flowchart LR
    subgraph EMU["Емулятор рухомого складу (Python + paho-mqtt)"]
        B1["BUS-101"]
        B2["BUS-102"]
        B3["BUS-103"]
    end

    subgraph BRK["Брокер повідомлень"]
        MQ["Eclipse Mosquitto (:1883)<br/>QoS 1 + Retain + LWT (offline)"]
    end

    subgraph OH["openHAB 4.x (:8080)"]
        TH["Generic MQTT Thing & Channels<br/>JSONPATH + JS (toLocation.js)"]
        SM["Semantic Model & .items<br/>Locations / Equipment / Points"]
        RL["Rules Engine (transport.rules)<br/>Update / Changed / Cron"]
        PS["Persistence (rrd4j)<br/>everyMinute / everyChange"]
        UI["MainUI<br/>«Карта» та «Маршрут»"]
    end

    B1 -->|"telemetry / status (LWT)"| MQ
    B2 -->|"telemetry / status (LWT)"| MQ
    B3 -->|"telemetry / status (LWT)"| MQ
    MQ --> TH
    TH --> SM
    SM --> RL
    SM --> PS
    SM --> UI
    RL --> UI
    PS --> UI
```

---

## Структура репозиторію

* `docker-compose.yml` - запуск контейнерів `eclipse-mosquitto:2` (`openhab-transport-mosquitto`) та `openhab/openhab:4.2.3` (`openhab-transport-ui`).
* `emulator/bus_emulator.py` - багатопотоковий емулятор автобусів `BUS-101`, `BUS-102`, `BUS-103` із розрахунком координат, швидкості, стану дверей, прогнозу прибуття на зупинки та Last Will (`offline`).
* `conf/things/transport.things` - MQTT Broker Bridge і `Thing topic` для кожного автобуса з каналами `location`, `speed`, `doors`, `status`, `arrivalBoard`.
* `conf/transform/toLocation.js` - трансформація JSON-координат (`lat`, `lon`) у формат `"lat,lon"` для `Location` Item.
* `conf/items/transport.items` - семантична модель, групи агрегації, `Location` зупинок/автобусів, табло зупинок і алерти.
* `conf/persistence/rrd4j.persist` - збереження історії показників швидкості та максимального інтервалу руху для побудови графіків.
* `conf/rules/transport.rules` - правила розрахунку табло зупинок, контролю інтервалу руху (`> 15 хв`) та виявлення втрати зв'язку / відсутності даних (`> 60 с`).
* `ui/page_map.yaml` та `ui/page_route.yaml` - експортовані YAML-конфігурації сторінок диспетчера в MainUI.
* `docs/screenshots/` - скріншоти інтерфейсу (`docs/screenshots/карта.jpg`, `docs/screenshots/маршрут.png`).

---

## Семантична модель та Items (`conf/items/transport.items`)

| Рівень моделі | Елемент | Тип / Теги | Призначення |
| :--- | :--- | :--- | :--- |
| **Location** | `RouteR45` | `Location`, `["Location"]` | Маршрут R-45 (батьківська локація для зупинок та автобусів) |
| **Location** | `StopLivoberezhna`, `StopSobornosti`, `StopDarnytska` | `Location`, `["Location"]` | Координати зупинок маршруту R-45 |
| **Equipment** | `Bus101`, `Bus102`, `Bus103` | `Group`, `["Vehicle"]` | Одиниці рухомого складу на маршруті |
| **Point** | `Bus101_Location` .. `Bus103_Location` | `Location`, `["Location"]` | Поточні координати автобуса (`JS:toLocation.js`) |
| **Point** | `Bus101_Speed` .. `Bus103_Speed` | `Number`, `["Measurement", "Speed"]` | Швидкість автобуса в км/год (`JSONPATH:$.speedKmh`), зберігається в `rrd4j` |
| **Point** | `Bus101_Doors` .. `Bus103_Doors` | `String`, `["Status"]` | Стан дверей (`OPEN` / `CLOSED`) |
| **Point** | `Bus101_Status` .. `Bus103_Status` | `String`, `["Status"]` | Статус зв'язку (`online` / `offline` через MQTT LWT) |
| **Point / Info** | `StopBoard_Livoberezhna`, `StopBoard_Sobornosti` | `String`, `["Info"]` | Табло прогнозу прибуття на зупинки |
| **Point / Alarm** | `Alert_Headway`, `Alert_Connection` | `String`, `["Alarm"]` | Повідомлення про порушення інтервалу та втрату зв'язку |
| **Point / Measurement** | `MaxBusGapMinutes` | `Number`, `["Measurement"]` | Оцінений максимальний часовий інтервал між автобусами (хв) |

---

## Правила автоматизації (`conf/rules/transport.rules`)

| Правило | Тригер | Умова | Дія |
| :--- | :--- | :--- | :--- |
| **1. Оновлення табло зупинок та контроль інтервалу руху** | `Member of gBusLocations received update` | Наявні актуальні координати/статуси автобусів; оцінений інтервал порівнюється з порогом `15.0` хв | Оновлює `StopBoard_Livoberezhna` і `StopBoard_Sobornosti`, записує `MaxBusGapMinutes` та формує попередження в `Alert_Headway` при інтервалі `> 15` хв |
| **2. Контроль статусу зв'язку автобусів (MQTT LWT)** | `Member of gBusStatuses changed` | Новий стан `offline` або відновлення `online` | Формує критичний алерт у `Alert_Connection` та пише повідомлення в лог openHAB при `offline`; знімає алерт, коли всі автобуси знову `online` |
| **3. Періодична перевірка таймауту телеметрії (> 60 с)** | `Time cron "0/15 * * * * ?"` | Від моменту останнього оновлення координат минуло `> 60` секунд або є автобуси зі статусом `offline` | Піднімає `Alert_Connection`, встановлює інтервал порушення (`18.5` хв) та оновлює `Alert_Headway` |

---

## Persistence (`rrd4j`) та сторінки MainUI

У `conf/persistence/rrd4j.persist` налаштовано збереження (`everyMinute`, `everyChange`, `restoreOnStartup`) для `Bus101_Speed`, `Bus102_Speed`, `Bus103_Speed`, `gBusSpeeds` та `MaxBusGapMinutes`. Це дозволяє будувати часові графіки швидкості й динаміки показників на сторінці **«Маршрут»** (`ui/page_route.yaml`), тоді як сторінка **«Карта»** (`ui/page_map.yaml`) відображає позиції автобусів та зупинок на шарі `OpenStreetMap.Mapnik`.

### Скріншоти інтерфейсу

* Сторінка **«Карта»** з позиціями автобусів та зупинок маршруту R-45:

![Сторінка Карта](docs/screenshots/карта.jpg)

* Сторінка **«Маршрут»** із журналом алертів, табло зупинок і списком автобусів:

![Сторінка Маршрут](docs/screenshots/маршрут.png)

---

## Декларація використання ШІ

* **Назва інструменту ШІ:** Gemini.
* **Мета використання:** ШІ використовувались для перевірки та часткового виправлення коду.
* **Текстовий запит (промпт):**
  > «Перевір, чи коректно обчислюється відстань до зупинки у правилі openHAB Rules DSL, і виправ можливу помилку з типом числа».
* **Фрагменти згенерованого / виправленого контенту, що увійшли до роботи:**
  ```xtend
  val pt = locItem.state as PointType
  val sp = if (spItem.state instanceof Number && (spItem.state as Number).doubleValue > 12.0) (spItem.state as Number).doubleValue else 28.0
  val d1 = pt.distanceFrom(stop1).doubleValue
  ```
