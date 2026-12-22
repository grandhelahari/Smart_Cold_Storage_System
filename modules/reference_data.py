"""Editable *starting* reference profiles. These are generic project reference values,
NOT regulatory food-safety standards. Users configure their own ranges per category,
and per room, in Thresholds."""

CLASSES = ["Fresh", "At Risk", "Spoiled"]

# name -> (temp_min, temp_max, hum_min, hum_max, reference_shelf_life_days)
DEFAULT_CATEGORY_PROFILES = {
    "Fruits":            (2.0, 8.0, 85.0, 95.0, 14),
    "Vegetables":        (0.0, 6.0, 90.0, 98.0, 10),
    "Dairy":             (1.0, 4.0, 70.0, 85.0, 14),
    "Meat":              (-2.0, 2.0, 80.0, 90.0, 5),
    "Fish":              (-1.0, 2.0, 90.0, 95.0, 3),
    "Bakery":            (2.0, 6.0, 50.0, 65.0, 7),
    "Other Perishables": (2.0, 6.0, 60.0, 85.0, 7),
}

# Controlled mapping table for inconsistent category names (never silently create categories)
CATEGORY_ALIASES = {
    "fruit": "Fruits", "fruits": "Fruits",
    "veg": "Vegetables", "veggies": "Vegetables", "vegetable": "Vegetables", "vegetables": "Vegetables",
    "milk": "Dairy", "dairy": "Dairy", "cheese": "Dairy",
    "meat": "Meat", "beef": "Meat", "chicken": "Meat", "poultry": "Meat",
    "fish": "Fish", "seafood": "Fish",
    "bakery": "Bakery", "bread": "Bakery",
    "other": "Other Perishables", "other perishables": "Other Perishables",
    "other perishable": "Other Perishables",
}

LABEL_ALIASES = {
    "fresh": "Fresh", "good": "Fresh", "safe": "Fresh", "0": "Fresh",
    "at risk": "At Risk", "at-risk": "At Risk", "atrisk": "At Risk", "risk": "At Risk",
    "warning": "At Risk", "1": "At Risk",
    "spoiled": "Spoiled", "spoilt": "Spoiled", "bad": "Spoiled", "rotten": "Spoiled", "2": "Spoiled",
}

SCENARIOS = {
    "Stable Storage": "Readings stay near the room set-point with small random noise.",
    "Gradual Temperature Rise": "Temperature drifts upward steadily across the run.",
    "Humidity Fluctuation": "Humidity oscillates widely around its set-point.",
    "Door-Open-like Disturbance": "Short sharp temperature excursions that recover (software scenario, not a real event).",
    "Prolonged Unsafe Conditions": "Temperature and humidity stay outside safe range for most of the run.",
}
