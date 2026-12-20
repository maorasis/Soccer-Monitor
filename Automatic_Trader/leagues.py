"""Markets (leagues) the bot can trade, copied from football_monitor/config_manager.py.

Names are the exact league names football_monitor writes into its alert log, so a league is enabled or not by name.
tests/test_settings.py fails when this list drifts from the soccer bot's.
"""

SUPPORTED_LEAGUES = {
    'Premier League': '🏴\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f',
    'La Liga': '🇪🇸',
    'Serie A': '🇮🇹',
    'Bundesliga': '🇩🇪',
    'Ligue 1': '🇫🇷',
    'Primeira Liga': '🇵🇹',
    'Eredivisie': '🇳🇱',
    'Israeli Premier League': '🇮🇱',
    'Belgian Pro League': '🇧🇪',
    'Swiss Super League': '🇨🇭',
    'World Cup': '🌍',
    'Euro Championship': '🇪🇺',
    'UEFA Nations League': '🇪🇺',
    'Champions League': '🇪🇺',
    'Europa League': '🇪🇺',
    'Conference League': '🇪🇺',
    'FA Cup': '🏴\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f',
    'Carabao Cup': '🏴\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f',
    'Copa del Rey': '🇪🇸',
    'DFB Pokal': '🇩🇪',
    'Coppa Italia': '🇮🇹',
}

DEFAULT_ACTIVE_LEAGUES = [
    'Premier League',
    'La Liga',
    'Serie A',
    'Bundesliga',
    'Ligue 1',
    'Primeira Liga',
    'Eredivisie',
    'Israeli Premier League',
    'Belgian Pro League',
    'Swiss Super League',
    'World Cup',
    'UEFA Nations League',
]
