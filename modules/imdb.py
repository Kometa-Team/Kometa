import csv
import gzip
import json
import math
import os
import re
import shutil
from typing import Literal, overload

from lxml.etree import ParserError

from modules import util
from modules.util import DatasetUnavailable, Failed, ServiceError

logger = util.logger

builders = ["imdb_list", "imdb_id", "imdb_chart", "imdb_watchlist", "imdb_search", "imdb_award"]
movie_charts = ["box_office", "popular_movies", "top_movies", "top_english", "lowest_rated", "top_indian", "top_tamil", "top_telugu", "top_malayalam", "trending_india", "trending_tamil", "trending_telugu"]
show_charts = ["popular_shows", "top_shows", "trending_india"]
charts = {
    "box_office": "Box Office",
    "popular_movies": "Most Popular Movies",
    "popular_shows": "Most Popular TV Shows",
    "top_movies": "Top 250 Movies",
    "top_shows": "Top 250 TV Shows",
    "top_english": "Top Rated English Movies",
    "lowest_rated": "Lowest Rated Movies",
    "top_tamil": "Top Rated Tamil Movies",
    "top_telugu": "Top Rated Telugu Movies",
    "top_malayalam": "Top Rated Malayalam Movies",
    "trending_india": "Trending Indian Movies & Shows",
    "trending_tamil": "Trending Tamil Movies",
    "trending_telugu": "Trending Telugu Movies",
    "top_indian": "Top Rated Indian Movies",
}
chart_urls = {
    "box_office": "chart/boxoffice",
    "popular_movies": "chart/moviemeter",
    "popular_shows": "chart/tvmeter",
    "top_movies": "chart/top",
    "top_shows": "chart/toptv",
    "top_english": "chart/top-english-movies",
    "lowest_rated": "chart/bottom",
    "top_indian": "india/top-rated-indian-movies",
    "top_tamil": "india/top-rated-tamil-movies",
    "top_telugu": "india/top-rated-telugu-movies",
    "top_malayalam": "india/top-rated-malayalam-movies",
    "trending_india": "india/upcoming",
    "trending_tamil": "india/tamil",
    "trending_telugu": "india/telugu",
}

# Direct GraphQL chart query mapping — each chart maps to a specific GraphQL API query
# that returns exact chart data in correct rank order (bypasses HTML scraping + AWS WAF)
chart_graphql_map = {
    # chartTitles query: returns edges->node->id, has total field
    "top_movies": {"query": "chartTitles", "chartType": "TOP_RATED_MOVIES", "first": 250},
    "top_shows": {"query": "chartTitles", "chartType": "TOP_RATED_TV_SHOWS", "first": 250},
    "popular_movies": {"query": "chartTitles", "chartType": "MOST_POPULAR_MOVIES", "first": 100},
    "popular_shows": {"query": "chartTitles", "chartType": "MOST_POPULAR_TV_SHOWS", "first": 100},
    "lowest_rated": {"query": "chartTitles", "chartType": "LOWEST_RATED_MOVIES", "first": 100},
    "top_english": {"query": "chartTitles", "chartType": "TOP_RATED_ENGLISH_MOVIES", "first": 250},
    "top_indian": {"query": "chartTitles", "chartType": "TOP_RATED_INDIAN_MOVIES", "first": 250},
    "top_tamil": {"query": "chartTitles", "chartType": "TOP_RATED_TAMIL_MOVIES", "first": 250},
    "top_telugu": {"query": "chartTitles", "chartType": "TOP_RATED_TELUGU_MOVIES", "first": 250},
    "top_malayalam": {"query": "chartTitles", "chartType": "TOP_RATED_MALAYALAM_MOVIES", "first": 250},
    # boxOfficeWeekendChart query: returns entries->title->id
    "box_office": {"query": "boxOfficeWeekendChart"},
    # topTrendingSetsPredefined query: returns edges->node->item->...on Title->id
    "trending_india": {"query": "topTrendingSetsPredefined", "predefined": "INDIA_TITLE_TRENDS_UPCOMING", "first": 50},
    "trending_tamil": {"query": "topTrendingSetsPredefined", "predefined": "INDIA_TITLE_TRENDS_RELEASED_TAMIL", "first": 200},
    "trending_telugu": {"query": "topTrendingSetsPredefined", "predefined": "INDIA_TITLE_TRENDS_RELEASED_TELUGU", "first": 200},
}

imdb_search_attributes = [
    "limit",
    "sort_by",
    "title",
    "type",
    "type.not",
    "release.after",
    "release.before",
    "rating.gte",
    "rating.lte",
    "votes.gte",
    "votes.lte",
    "genre",
    "genre.any",
    "genre.not",
    "interests",
    "interests.any",
    "interests.not",
    "topic",
    "topic.any",
    "topic.not",
    "alternate_version",
    "alternate_version.any",
    "alternate_version.not",
    "crazy_credit",
    "crazy_credit.any",
    "crazy_credit.not",
    "location",
    "location.any",
    "location.not",
    "goof",
    "goof.any",
    "goof.not",
    "plot",
    "plot.any",
    "plot.not",
    "quote",
    "quote.any",
    "quote.not",
    "soundtrack",
    "soundtrack.any",
    "soundtrack.not",
    "trivia",
    "trivia.any",
    "trivia.not",
    "event",
    "event.winning",
    "imdb_top",
    "imdb_bottom",
    "company",
    "content_rating",
    "country",
    "country.any",
    "country.not",
    "country.origin",
    "keyword",
    "keyword.any",
    "keyword.not",
    "series",
    "series.not",
    "list",
    "list.any",
    "list.not",
    "language",
    "language.any",
    "language.not",
    "language.primary",
    "popularity.gte",
    "popularity.lte",
    "character",
    "cast",
    "cast.any",
    "cast.not",
    "runtime.gte",
    "runtime.lte",
    "adult",
]
sort_by_options = {
    "popularity": "POPULARITY",
    "title": "TITLE_REGIONAL",
    "rating": "USER_RATING",
    "votes": "USER_RATING_COUNT",
    "box_office": "BOX_OFFICE_GROSS_DOMESTIC",
    "runtime": "RUNTIME",
    "year": "YEAR",
    "release": "RELEASE_DATE",
}
sort_options = [f"{a}.{d}" for a in sort_by_options for d in ["asc", "desc"]]
list_sort_by_options = {
    "custom": "LIST_ORDER",
    "popularity": "POPULARITY",
    "title": "TITLE_REGIONAL",
    "rating": "USER_RATING",
    "votes": "USER_RATING_COUNT",
    "runtime": "RUNTIME",
    "added": "DATE_ADDED",
    "release": "RELEASE_DATE",
}
list_sort_options = [f"{a}.{d}" for a in list_sort_by_options for d in ["asc", "desc"]]
title_type_options = {
    "movie": "movie",
    "tv_series": "tvSeries",
    "short": "short",
    "tv_episode": "tvEpisode",
    "tv_mini_series": "tvMiniSeries",
    "tv_movie": "tvMovie",
    "tv_special": "tvSpecial",
    "tv_short": "tvShort",
    "video_game": "videoGame",
    "video": "video",
    "music_video": "musicVideo",
    "podcast_series": "podcastSeries",
    "podcast_episode": "podcastEpisode",
}
genre_options = {
    a.lower(): a
    for a in [
        "Action",
        "Adventure",
        "Animation",
        "Biography",
        "Comedy",
        "Documentary",
        "Drama",
        "Crime",
        "Family",
        "History",
        "News",
        "Short",
        "Western",
        "Sport",
        "Reality-TV",
        "Horror",
        "Fantasy",
        "Film-Noir",
        "Music",
        "Romance",
        "Talk-Show",
        "Thriller",
        "War",
        "Sci-Fi",
        "Musical",
        "Mystery",
        "Game-Show",
    ]
}
# Fallback snapshot of IMDb's interest catalog (name -> in-id). Kometa prefers a live copy fetched
# from interests_url at runtime (auto-refreshed by a scheduled Action in the IMDb-Interests repo); this
# hardcoded map is only used when that fetch fails. Regenerate with the generator staged at
# .github/imdb-interests-repo-files/generate_interests.py (which also produces the repo's INTERESTS.json).
interest_options_fallback = {
    "action": "in0000001",
    "action_epic": "in0000002",
    "b_action": "in0000003",
    "car_action": "in0000004",
    "disaster": "in0000005",
    "martial_arts": "in0000006",
    "one_person_army_action": "in0000007",
    "superhero": "in0000008",
    "sword_&_sandal": "in0000009",
    "war": "in0000010",
    "war_epic": "in0000011",
    "adventure": "in0000012",
    "desert_adventure": "in0000013",
    "dinosaur_adventure": "in0000014",
    "adventure_epic": "in0000015",
    "globetrotting_adventure": "in0000016",
    "jungle_adventure": "in0000017",
    "mountain_adventure": "in0000018",
    "quest": "in0000019",
    "road_trip": "in0000020",
    "sea_adventure": "in0000021",
    "swashbuckler": "in0000022",
    "teen_adventure": "in0000023",
    "urban_adventure": "in0000024",
    "adult_animation": "in0000025",
    "animation": "in0000026",
    "anime": "in0000027",
    "computer_animation": "in0000028",
    "hand_drawn_animation": "in0000029",
    "stop_motion_animation": "in0000030",
    "body_swap_comedy": "in0000031",
    "buddy_comedy": "in0000032",
    "buddy_cop": "in0000033",
    "comedy": "in0000034",
    "dark_comedy": "in0000035",
    "farce": "in0000036",
    "high_concept_comedy": "in0000037",
    "mockumentary": "in0000038",
    "parody": "in0000039",
    "quirky_comedy": "in0000040",
    "raunchy_comedy": "in0000041",
    "satire": "in0000042",
    "screwball_comedy": "in0000043",
    "sitcom": "in0000044",
    "sketch_comedy": "in0000045",
    "slapstick": "in0000046",
    "stand_up": "in0000047",
    "stoner_comedy": "in0000048",
    "teen_comedy": "in0000049",
    "caper": "in0000050",
    "cop_drama": "in0000051",
    "crime": "in0000052",
    "drug_crime": "in0000053",
    "film_noir": "in0000054",
    "gangster": "in0000055",
    "heist": "in0000056",
    "police_procedural": "in0000057",
    "true_crime": "in0000058",
    "crime_documentary": "in0000059",
    "documentary": "in0000060",
    "docuseries": "in0000061",
    "faith_&_spirituality_documentary": "in0000062",
    "food_documentary": "in0000063",
    "history_documentary": "in0000064",
    "military_documentary": "in0000065",
    "music_documentary": "in0000066",
    "nature_documentary": "in0000067",
    "political_documentary": "in0000068",
    "science_&_technology_documentary": "in0000069",
    "sports_documentary": "in0000070",
    "travel_documentary": "in0000071",
    "biography": "in0000072",
    "coming_of_age": "in0000073",
    "costume_drama": "in0000074",
    "docudrama": "in0000075",
    "drama": "in0000076",
    "epic": "in0000077",
    "financial_drama": "in0000078",
    "historical_epic": "in0000079",
    "history": "in0000080",
    "legal_drama": "in0000081",
    "medical_drama": "in0000082",
    "period_drama": "in0000083",
    "political_drama": "in0000084",
    "prison_drama": "in0000085",
    "psychological_drama": "in0000086",
    "showbiz_drama": "in0000087",
    "soap_opera": "in0000088",
    "teen_drama": "in0000089",
    "tragedy": "in0000090",
    "workplace_drama": "in0000091",
    "animal_adventure": "in0000092",
    "family": "in0000093",
    "dark_fantasy": "in0000095",
    "fantasy_epic": "in0000096",
    "fairy_tale": "in0000097",
    "fantasy": "in0000098",
    "supernatural_fantasy": "in0000099",
    "sword_&_sorcery": "in0000100",
    "teen_fantasy": "in0000101",
    "beauty_competition": "in0000102",
    "cooking_competition": "in0000103",
    "quiz_show": "in0000104",
    "game_show": "in0000105",
    "survival_competition": "in0000106",
    "talent_competition": "in0000107",
    "b_horror": "in0000108",
    "body_horror": "in0000109",
    "folk_horror": "in0000110",
    "found_footage_horror": "in0000111",
    "horror": "in0000112",
    "monster_horror": "in0000113",
    "psychological_horror": "in0000114",
    "slasher_horror": "in0000115",
    "splatter_horror": "in0000116",
    "supernatural_horror": "in0000117",
    "teen_horror": "in0000118",
    "vampire_horror": "in0000119",
    "werewolf_horror": "in0000120",
    "witch_horror": "in0000121",
    "zombie_horror": "in0000122",
    "beauty_makeover": "in0000123",
    "cooking_&_food": "in0000124",
    "home_improvement": "in0000125",
    "lifestyle": "in0000126",
    "talk_show": "in0000127",
    "travel": "in0000128",
    "concert": "in0000129",
    "music": "in0000130",
    "classic_musical": "in0000131",
    "jukebox_musical": "in0000132",
    "musical": "in0000133",
    "pop_musical": "in0000134",
    "rock_musical": "in0000135",
    "bumbling_detective": "in0000136",
    "cozy_mystery": "in0000137",
    "hard_boiled_detective": "in0000138",
    "mystery": "in0000139",
    "suspense_mystery": "in0000140",
    "whodunnit": "in0000141",
    "business_reality_tv": "in0000142",
    "crime_reality_tv": "in0000143",
    "dating_reality_tv": "in0000144",
    "docusoap_reality_tv": "in0000145",
    "hidden_camera": "in0000146",
    "paranormal_reality_tv": "in0000147",
    "reality_tv": "in0000148",
    "dark_romance": "in0000149",
    "romantic_epic": "in0000150",
    "feel_good_romance": "in0000151",
    "romance": "in0000152",
    "romantic_comedy": "in0000153",
    "steamy_romance": "in0000154",
    "teen_romance": "in0000155",
    "tragic_romance": "in0000156",
    "alien_invasion": "in0000157",
    "artificial_intelligence": "in0000158",
    "cyberpunk": "in0000159",
    "dystopian_sci_fi": "in0000160",
    "kaiju": "in0000161",
    "sci_fi": "in0000162",
    "sci_fi_epic": "in0000163",
    "space_sci_fi": "in0000164",
    "steampunk": "in0000165",
    "time_travel": "in0000166",
    "baseball": "in0000167",
    "basketball": "in0000168",
    "boxing": "in0000169",
    "extreme_sport": "in0000170",
    "football": "in0000171",
    "motorsport": "in0000172",
    "soccer": "in0000173",
    "sport": "in0000174",
    "water_sport": "in0000175",
    "conspiracy_thriller": "in0000176",
    "cyber_thriller": "in0000177",
    "erotic_thriller": "in0000178",
    "giallo": "in0000179",
    "legal_thriller": "in0000180",
    "political_thriller": "in0000181",
    "psychological_thriller": "in0000182",
    "serial_killer": "in0000183",
    "spy": "in0000184",
    "survival": "in0000185",
    "thriller": "in0000186",
    "classical_western": "in0000187",
    "contemporary_western": "in0000188",
    "western_epic": "in0000189",
    "spaghetti_western": "in0000190",
    "western": "in0000191",
    "holiday": "in0000192",
    "holiday_animation": "in0000193",
    "holiday_comedy": "in0000194",
    "holiday_family": "in0000195",
    "holiday_romance": "in0000196",
    "gun_fu": "in0000197",
    "kung_fu": "in0000198",
    "samurai": "in0000199",
    "wuxia": "in0000200",
    "isekai": "in0000201",
    "iyashikei": "in0000202",
    "josei": "in0000203",
    "mecha": "in0000204",
    "seinen": "in0000205",
    "shōnen": "in0000206",
    "shōjo": "in0000207",
    "slice_of_life": "in0000208",
    "korean_drama": "in0000209",
    "telenovela": "in0000210",
    "news": "in0000211",
    "short": "in0000212",
    "arabic": "in0000213",
    "bengali": "in0000214",
    "cantonese": "in0000215",
    "dutch": "in0000216",
    "filipino": "in0000217",
    "finnish": "in0000218",
    "french": "in0000219",
    "german": "in0000220",
    "greek": "in0000221",
    "hindi": "in0000222",
    "italian": "in0000223",
    "japanese": "in0000224",
    "korean": "in0000225",
    "mandarin": "in0000226",
    "marathi": "in0000227",
    "norwegian": "in0000228",
    "persian": "in0000229",
    "portuguese": "in0000230",
    "punjabi": "in0000231",
    "russian": "in0000232",
    "spanish": "in0000233",
    "swedish": "in0000234",
    "tamil": "in0000235",
    "telugu": "in0000236",
    "thai": "in0000237",
    "turkish": "in0000238",
    "urdu": "in0000239",
    "malayalam": "in0000240",
    "kannada": "in0000241",
    "danish": "in0000242",
    "star_wars": "in0000243",
    "dc": "in0000244",
    "transformers": "in0000245",
    "power_rangers": "in0000246",
    "star_trek": "in0000247",
    "marvel": "in0000248",
    "lego": "in0000249",
    "dragon_ball": "in0000250",
    "one_piece": "in0000251",
    "pokémon": "in0000252",
    "rupaul's_drag_race": "in0000253",
    "love_island": "in0000254",
    "evangelion": "in0000255",
    "gundam": "in0000256",
    "kamen_rider": "in0000257",
    "naruto": "in0000258",
    "yu_gi_oh!": "in0000259",
    "love_is_blind": "in0000261",
    "90_day_fiancé": "in0000262",
    "big_brother": "in0000263",
    "degrassi": "in0000264",
    "alien": "in0000265",
    "james_bond": "in0000266",
    "despicable_me": "in0000267",
    "shrek": "in0000268",
    "the_real_housewives": "in0000269",
    "doctor_who": "in0000270",
    "teenage_mutant_ninja_turtles": "in0000271",
    "toy_story": "in0000272",
    "fast_&_furious": "in0000273",
    "breaking_bad": "in0000274",
    "planet_of_the_apes": "in0000275",
    "predator": "in0000276",
    "saw": "in0000277",
    "battlestar_galactica": "in0000278",
    "the_lord_of_the_rings": "in0000279",
    "masters_of_the_universe": "in0000280",
    "harry_potter": "in0000281",
    "the_walking_dead": "in0000282",
    "jurassic_park": "in0000283",
    "mission:_impossible": "in0000284",
    "godzilla": "in0000285",
    "terminator": "in0000286",
    "the_conjuring_universe": "in0000287",
    "spongebob_squarepants": "in0000288",
    "the_chronicles_of_narnia": "in0000289",
    "evil_dead": "in0000290",
    "john_wick": "in0000291",
    "scream": "in0000292",
    "frozen": "in0000293",
    "kung_fu_panda": "in0000294",
    "stargate": "in0000295",
    "blade_runner": "in0000296",
    "dune": "in0000297",
    "indiana_jones": "in0000298",
    "super_mario_bros": "in0000299",
    "the_witcher": "in0000300",
    "spy_universe_yash_raj_films": "in0000301",
    "pitch_perfect": "in0000302",
    "the_hunger_games": "in0000303",
    "the_matrix": "in0000304",
    "maddock_horror_comedy_universe": "in0000305",
    "golmaal": "in0000306",
    "rohit_shetty_cop_universe": "in0000307",
    "housefull": "in0000308",
    "scooby_doo": "in0000309",
    "micro_drama": "in0000310",
    "buffyverse": "in0000311",
    "avatar:_the_last_airbender": "in0000312",
    "the_addams_family": "in0000313",
    "resident_evil": "in0000314",
    "jason_statham_action": "in0000315",
}
topic_options = {
    "alternate_version": "ALTERNATE_VERSION",
    "award": "AWARD",
    "business_info": "BUSINESS_INFO",
    "crazy_credit": "CRAZY_CREDIT",
    "goof": "GOOF",
    "location": "LOCATION",
    "plot": "PLOT",
    "quote": "QUOTE",
    "soundtrack": "SOUNDTRACK",
    "technical": "TECHNICAL",
    "trivia": "TRIVIA",
}
company_options = {
    "fox": ["co0000756", "co0176225", "co0201557", "co0017497"],
    "dreamworks": ["co0067641", "co0040938", "co0252576", "co0003158"],
    "mgm": ["co0007143", "co0026841"],
    "paramount": ["co0023400"],
    "sony": ["co0050868", "co0026545", "co0121181"],
    "universal": ["co0005073", "co0055277", "co0042399"],
    "disney": ["co0008970", "co0017902", "co0098836", "co0059516", "co0092035", "co0049348"],
    "warner": ["co0002663", "co0005035", "co0863266", "co0072876", "co0080422", "co0046718"],
}
event_options = {
    "cannes": {"eventId": "ev0000147"},
    "choice": {"eventId": "ev0000133"},
    "spirit": {"eventId": "ev0000349"},
    "sundance": {"eventId": "ev0000631"},
    "bafta": {"eventId": "ev0000123"},
    "oscar": {"eventId": "ev0000003"},
    "emmy": {"eventId": "ev0000223"},
    "golden": {"eventId": "ev0000292"},
    "oscar_picture": {"eventId": "ev0000003", "searchAwardCategoryId": "bestPicture"},
    "oscar_director": {"eventId": "ev0000003", "searchAwardCategoryId": "bestDirector"},
    "national_film_board_preserved": {"eventId": "ev0000468"},
    "razzie": {"eventId": "ev0000558"},
}
base_url = "https://www.imdb.com"
service_url = "https://utilities.kometa.wiki/imdb-service"
# Kometa Utilities POST /ratings and POST /genre reject bodies larger than this (service default).
ratings_batch_max = 1000
genres_batch_max = 1000
git_base = "https://raw.githubusercontent.com/Kometa-Team/IMDb-Awards/master"
search_hash_url = "https://raw.githubusercontent.com/Kometa-Team/IMDb-Hash/master/HASH"
list_hash_url = "https://raw.githubusercontent.com/Kometa-Team/IMDb-Hash/master/LIST_HASH"
watchlist_hash_url = "https://raw.githubusercontent.com/Kometa-Team/IMDb-Hash/master/WATCHLIST_HASH"
interests_url = "https://raw.githubusercontent.com/Kometa-Team/IMDb-Interests/main/INTERESTS.json"
graphql_url = "https://api.graphql.imdb.com/"
list_url = f"{base_url}/list/ls"


class IMDb:
    def __init__(self, requests, cache, default_dir):
        self.requests = requests
        self.cache = cache
        self.default_dir = default_dir
        self._service_available = True
        self._direct_ratings = {}
        self._direct_genres = {}
        self._episode_ratings_cache = {}
        self._ratings = None
        self._genres = None
        self._basics_ids = None
        self._episode_ratings = {}
        self._episode_ratings_complete = False
        self._episode_full_read_failed = False
        self._episode_failed_shows = set()
        self._git_events = {}
        self._git_events_validation = None
        self._web_events = {}
        self._web_event_validation = {}
        self._search_hash = None
        self._list_hash = None
        self._watchlist_hash = None
        self._interest_options = None
        self.loaded_lists = {}

    def _request(self, url, language=None, xpath=None, params=None, page_props=False):
        if logger:
            logger.trace(f"URL: {url}")
        if params and logger:
            logger.trace(f"Params: {params}")
        try:
            response = self.requests.get_cloudscrape_html(url, params=params, language=language)
        except ParserError as e:
            raise ServiceError(f"IMDb Error: Empty or unreadable page returned by {url}. Retry later; if this persists, check that IMDb is accessible from the Kometa host.") from e
        except Exception as e:
            raise Failed(e)
        if page_props:
            return json.loads(response.xpath("//script[@id='__NEXT_DATA__']/text()")[0])["props"]["pageProps"]
        return response.xpath(xpath) if xpath else response

    def _graph_request(self, json_data):
        response = self.requests.post(
            graphql_url,
            headers={
                "content-type": "application/json",
                "x-imdb-client-name": "imdb-web-next",
            },
            json=json_data,
        )
        if response.status_code >= 400:
            raise Failed(f"IMDb Error: GraphQL request failed with HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as e:
            raise Failed("IMDb Error: GraphQL request returned a non-JSON response") from e

    def _service_request(self, endpoint, not_found_ok=False, params=None):
        url = f"{service_url}/{endpoint}"
        try:
            response = self.requests.get(url, params=params)
        except Exception as e:
            raise Failed(f"IMDb Service Error: {e}")
        if response.status_code == 404 and not_found_ok:
            return None
        if response.status_code >= 400:
            raise Failed(f"IMDb Service Error: {response.status_code} - {response.text}")
        try:
            return response.json()
        except ValueError:
            if logger:
                logger.error(str(response.content))
            raise Failed("IMDb Service Error: invalid JSON response")

    def _service_post(self, endpoint, body, not_found_ok=False):
        url = f"{service_url}/{endpoint}"
        try:
            response = self.requests.post(url, json=body)
        except Exception as e:
            raise Failed(f"IMDb Service Error: {e}")
        if response.status_code == 404 and not_found_ok:
            return None
        if response.status_code >= 400:
            raise Failed(f"IMDb Service Error: {response.status_code} - {response.text}")
        try:
            return response.json()
        except ValueError:
            if logger:
                logger.error(str(response.content))
            raise Failed("IMDb Service Error: invalid JSON response")

    @property
    def search_hash(self):
        if self._search_hash is None:
            self._search_hash = self.requests.get(search_hash_url).text.strip()
        return self._search_hash

    @property
    def list_hash(self):
        if self._list_hash is None:
            self._list_hash = self.requests.get(list_hash_url).text.strip()
        return self._list_hash

    @property
    def watchlist_hash(self):
        if self._watchlist_hash is None:
            self._watchlist_hash = self.requests.get(watchlist_hash_url).text.strip()
        return self._watchlist_hash

    @property
    def interest_options(self):
        """IMDb interest catalog (name -> in-id). Prefers a live copy fetched from interests_url
        (auto-refreshed in the IMDb-Interests repo) and falls back to the bundled snapshot on any failure,
        so a network/rate-limit hiccup can never break interest validation or search building."""
        if self._interest_options is None:
            try:
                data = self.requests.get_json(interests_url)
                if isinstance(data, dict) and data:
                    self._interest_options = {str(k): str(v) for k, v in data.items()}
                else:
                    raise Failed("IMDb Error: interests catalog response was empty or malformed")
            except Exception as e:
                if logger:
                    logger.debug(f"IMDb: Falling back to bundled interest catalog: {e}")
                self._interest_options = dict(interest_options_fallback)
        return self._interest_options

    def validate_imdb(self, err_type, method, imdb_dicts):
        valid_lists = []
        main = "list_id" if method == "imdb_list" else "user_id"
        for imdb_dict in util.get_list(imdb_dicts, split=True if isinstance(imdb_dicts, str) else False, return_none=False) or []:
            if not isinstance(imdb_dict, dict):
                imdb_dict = {main: imdb_dict}
            if "url" in imdb_dict and main not in imdb_dict:
                imdb_dict[main] = imdb_dict["url"]
            dict_methods = {dm.lower(): dm for dm in imdb_dict}
            if main not in dict_methods:
                raise Failed(f"{err_type} Error: {method} {main} attribute not found")
            elif imdb_dict[dict_methods[main]] is None:
                raise Failed(f"{err_type} Error: {method} {main} attribute is blank")
            else:
                main_data = str(imdb_dict[dict_methods[main]]).strip()
                if method == "imdb_list":
                    if main_data.startswith(f"{base_url}/search/"):
                        raise Failed(f"IMDb Error: URLs with https://www.imdb.com/search/ no longer works with {method} use imdb_search.")
                    if main_data.startswith(f"{base_url}/filmosearch/"):
                        raise Failed(f"IMDb Error: URLs with https://www.imdb.com/filmosearch/ no longer works with {method} use imdb_search.")
                    search = re.search(r"(ls\d+)", main_data)
                    if not search:
                        raise Failed(f"IMDb Error: {method} {main} must begin with ls (ex. ls005526372)")
                    new_dict = {main: search.group(1)}
                else:
                    # Extract user ID from a full watchlist URL (handles both ur### and p. formats)
                    url_match = re.search(r"imdb\.com/user/([^/?#]+)", main_data)
                    if url_match:
                        main_data = url_match.group(1)
                    user_id = None
                    if main_data.startswith("ur"):
                        try:
                            user_id = int(main_data[2:])
                        except ValueError:
                            pass
                    elif re.match(r"^p\.[A-Za-z0-9_-]+$", main_data):
                        user_id = main_data  # p. format: pass through as-is to the GraphQL API
                    if not user_id:
                        raise Failed(f"{err_type} Error: {method} {main}: {main_data} must be in the format 'ur########' or 'p.xxxxxxx' (or a full watchlist URL)")
                    new_dict = {main: main_data}

            if "limit" in dict_methods:
                if imdb_dict[dict_methods["limit"]] is None:
                    logger.warning(f"{err_type} Warning: {method} limit attribute is blank using 0 as default")
                else:
                    try:
                        value = int(str(imdb_dict[dict_methods["limit"]]))
                        if 0 <= value:
                            new_dict["limit"] = value
                    except ValueError:
                        pass
                if "limit" not in new_dict:
                    logger.warning(f"{err_type} Warning: {method} limit attribute: {imdb_dict[dict_methods['limit']]} must be an integer 0 or greater using 0 as default")
            if "limit" not in new_dict:
                new_dict["limit"] = 0

            if "sort_by" in dict_methods:
                new_dict["sort_by"] = util.parse(err_type, "sort_by", imdb_dict, methods=dict_methods, parent=method, default="custom.asc", options=list_sort_options)

            valid_lists.append(new_dict)
        return valid_lists

    def _json_operation(self, list_type):
        if list_type == "search":
            return "AdvancedTitleSearch", self.search_hash
        elif list_type == "list":
            return "TitleListMainPage", self.list_hash
        else:
            return "WatchListPageRefiner", self.watchlist_hash

    def _graphql_variables(self, data, list_type):
        page_limit = 250 if list_type == "search" else 100
        out = {
            "locale": "en-US",
            "first": data["limit"] if "limit" in data and 0 < data["limit"] < page_limit else page_limit,
        }

        def check_constraint(bases, mods, constraint, lower="", translation=None, range_name=None, obj_name=None):
            if not isinstance(bases, list):
                bases = [bases]
            if range_name and not isinstance(range_name, list):
                range_name = [range_name]
            for i, attr in enumerate(bases):
                attrs = [(f"{attr}.{m}" if m else attr, m, im) for m, im in mods]
                if any([m in data for m, _, _ in attrs]):
                    if constraint not in out:
                        out[constraint] = {}
                    range_data = {}
                    for full_attr, mod, imdb_mod in attrs:
                        if full_attr in data:
                            if range_name is not None:
                                range_data[imdb_mod] = data[full_attr]
                            elif obj_name is not None:
                                out[constraint][f"{imdb_mod}{lower}"] = [{obj_name: d} for d in data[full_attr]]
                            elif translation is None:
                                out[constraint][f"{imdb_mod}{lower}"] = data[full_attr]
                            elif isinstance(translation, tuple):
                                out[constraint][f"{imdb_mod}{lower}"] = [d.replace(translation[0], translation[1]) for d in data[full_attr]]
                            elif isinstance(translation, dict):
                                out[constraint][f"{imdb_mod}{lower}"] = [translation[d] if d in translation else d for d in data[full_attr]]
                    if range_data and range_name is not None:
                        out[constraint][range_name[i]] = range_data

        sort = data["sort_by"] if "sort_by" in data else "popularity.asc" if list_type == "search" else "custom.asc"
        sort_by, sort_order = sort.split(".")

        if list_type == "search":
            out["titleTypeConstraint"] = {"anyTitleTypeIds": [title_type_options[t] for t in data["type"]] if "type" in data else []}
            out["sortBy"] = sort_by_options[sort_by]
            out["sortOrder"] = sort_order.upper()

            check_constraint("type", [("not", "excludeTitleTypeIds")], "titleTypeConstraint", translation=title_type_options)
            check_constraint("release", [("after", "start"), ("before", "end")], "releaseDateConstraint", range_name="releaseDateRange")
            check_constraint("title", [("", "searchTerm")], "titleTextConstraint")
            check_constraint(["rating", "votes"], [("gte", "min"), ("lte", "max")], "userRatingsConstraint", range_name=["aggregateRatingRange", "ratingsCountRange"])
            check_constraint("genre", [("", "all"), ("any", "any"), ("not", "exclude")], "genreConstraint", lower="GenreIds", translation=genre_options)
            check_constraint("interests", [("", "all"), ("any", "any"), ("not", "exclude")], "interestConstraint", lower="InterestIds", translation=self.interest_options)
            check_constraint("topic", [("", "all"), ("any", "any"), ("not", "no")], "withTitleDataConstraint", lower="DataAvailable", translation=topic_options)
            check_constraint("alternate_version", [("", "all"), ("any", "any")], "alternateVersionMatchingConstraint", lower="AlternateVersionTextTerms")
            check_constraint("crazy_credit", [("", "all"), ("any", "any")], "crazyCreditMatchingConstraint", lower="CrazyCreditTextTerms")
            check_constraint("location", [("", "all"), ("any", "any")], "filmingLocationConstraint", lower="Locations")
            check_constraint("goof", [("", "all"), ("any", "any")], "goofMatchingConstraint", lower="GoofTextTerms")
            check_constraint("plot", [("", "all"), ("any", "any")], "plotMatchingConstraint", lower="PlotTextTerms")
            check_constraint("quote", [("", "all"), ("any", "any")], "quoteMatchingConstraint", lower="QuoteTextTerms")
            check_constraint("soundtrack", [("", "all"), ("any", "any")], "soundtrackMatchingConstraint", lower="SoundtrackTextTerms")
            check_constraint("trivia", [("", "all"), ("any", "any")], "triviaMatchingConstraint", lower="TriviaTextTerms")

            if "event" in data or "event.winning" in data:
                input_list = []
                if "event" in data:
                    input_list.extend([event_options[a] if a in event_options else {"eventId": a} for a in data["event"]])
                if "event.winning" in data:
                    for a in data["event.winning"]:
                        award_dict = event_options[a].copy() if a in event_options else {"eventId": a}
                        award_dict["winnerFilter"] = "WINNER_ONLY"
                        input_list.append(award_dict)
                out["awardConstraint"] = {"allEventNominations": input_list}

            if any([a in data for a in ["imdb_top", "imdb_bottom", "popularity.gte", "popularity.lte"]]):
                ranges = []
                if "imdb_top" in data:
                    ranges.append({"rankRange": {"max": data["imdb_top"]}, "rankedTitleListType": "TOP_RATED_MOVIES"})
                if "imdb_bottom" in data:
                    ranges.append({"rankRange": {"max": data["imdb_bottom"]}, "rankedTitleListType": "LOWEST_RATED_MOVIES"})
                if "popularity.gte" in data or "popularity.lte" in data:
                    num_range = {}
                    if "popularity.lte" in data:
                        num_range["max"] = data["popularity.lte"]
                    if "popularity.gte" in data:
                        num_range["min"] = data["popularity.gte"]
                    ranges.append({"rankRange": num_range, "rankedTitleListType": "TITLE_METER"})
                out["rankedTitleListConstraint"] = {"allRankedTitleLists": ranges}

            check_constraint("series", [("", "any"), ("not", "exclude")], "episodicConstraint", lower="SeriesIds")
            check_constraint("list", [("", "inAllLists"), ("any", "inAnyList"), ("not", "notInAnyList")], "listConstraint")

            if "company" in data:
                company_ids = []
                for c in data["company"]:
                    if c in company_options:
                        company_ids.extend(company_options[c])
                    else:
                        company_ids.append(c)
                out["creditedCompanyConstraint"] = {"anyCompanyIds": company_ids}

            check_constraint("content_rating", [("", "anyRegionCertificateRatings")], "certificateConstraint")
            check_constraint("country", [("", "all"), ("any", "any"), ("not", "exclude"), ("origin", "anyPrimary")], "originCountryConstraint", lower="Countries")
            check_constraint("keyword", [("", "all"), ("any", "any"), ("not", "exclude")], "keywordConstraint", lower="Keywords", translation=(" ", "-"))
            check_constraint("language", [("", "all"), ("any", "any"), ("not", "exclude"), ("primary", "anyPrimary")], "languageConstraint", lower="Languages")
            check_constraint("cast", [("", "all"), ("any", "any"), ("not", "exclude")], "titleCreditsConstraint", lower="Credits", obj_name="nameId")
            check_constraint("character", [("", "any")], "characterConstraint", lower="CharacterNames")
            check_constraint("runtime", [("gte", "min"), ("lte", "max")], "runtimeConstraint", range_name="runtimeRangeMinutes")

            if "adult" in data and data["adult"]:
                out["explicitContentConstraint"] = {"explicitContentFilter": "INCLUDE_ADULT"}
        else:
            if list_type == "list":
                out["lsConst"] = data["list_id"]
            else:
                out["urConst"] = data["user_id"]
            out["isInPace"] = False
            out["sort"] = {"by": list_sort_by_options[sort_by], "order": sort_order.upper()}

        logger.trace(out)
        return out

    def _graphql_json(self, data, list_type):
        out = self._graphql_variables(data, list_type)
        op, sha = self._json_operation(list_type)
        return {"operationName": op, "variables": out, "extensions": {"persistedQuery": {"version": 1, "sha256Hash": sha}}}

    def _resolve_profile_id(self, profile_id):
        """Resolve an IMDb p.xxxxxxx profileId to its internal ur### userId via the GraphQL userProfile query."""
        logger.debug(f"IMDb: Resolving p. profileId '{profile_id}' to ur userId")
        response = self._graph_request({"query": f'{{ userProfile(input: {{profileId: "{profile_id}"}}) {{ userId }} }}'})
        if "errors" in response:
            raise Failed(f"IMDb Error: Could not resolve watchlist profileId '{profile_id}': {response['errors'][0]['message']}")
        user_id = response.get("data", {}).get("userProfile", {}).get("userId")
        if not user_id:
            raise Failed(f"IMDb Error: No IMDb account found for profileId '{profile_id}'")
        logger.debug(f"IMDb: Resolved profileId '{profile_id}' -> userId '{user_id}'")
        return user_id

    def _pagination(self, data, list_type):
        if list_type == "watchlist" and re.match(r"^p\.", data["user_id"]):
            data = {**data, "user_id": self._resolve_profile_id(data["user_id"])}
        is_list = list_type != "search"
        if not is_list:
            out = self._graphql_variables(data, "search")
            constraints = {k: v for k, v in out.items() if k not in ("locale", "first", "sortBy", "sortOrder")}
            sort = {"sortBy": out["sortBy"], "sortOrder": out["sortOrder"]}
            body = {"constraints": constraints, "sort": sort}
            if data.get("limit", 0) > 0:
                body["limit"] = data["limit"]
            if logger:
                logger.ghost("Querying Kometa IMDb Service")
            response = self._service_post("search/advanced", body) or {}
            if logger:
                logger.exorcise()
            imdb_ids = response.get("results", [])
            if not imdb_ids:
                raise Failed("IMDb Error: No IMDb IDs Found")
            return imdb_ids
        json_obj = self._graphql_json(data, list_type)
        loaded_lists = self.loaded_lists
        list_key = (json.dumps(json_obj, sort_keys=True), data["limit"])
        if list_key in loaded_lists:
            return list(loaded_lists[list_key])
        item_count = 100
        imdb_ids = []
        logger.ghost("Parsing Page 1")
        response_json = self._graph_request(json_obj)
        if "errors" in response_json:
            if list_type == "list" and "list_id" in data:
                list_id = data["list_id"]
            elif list_type == "watchlist" and "user_id" in data:
                list_id = data["user_id"]
            else:
                list_id = None
            if list_id and response_json["errors"][0]["extensions"]["code"] == "RESOURCE_NOT_FOUND":
                raise Failed(f"IMDb Error: List {list_id} does not exist")
            elif list_id and response_json["errors"][0]["extensions"]["code"] == "FORBIDDEN":
                raise Failed(f"IMDb Error: List {list_id} is private and cannot be accessed")
            else:
                logger.trace(response_json["errors"])
                raise Failed(f"IMDb Error: {response_json['errors'][0]['message']}")
        step = "list" if list_type == "list" else "predefinedList"
        if list_type == "watchlist" and response_json["data"].get("predefinedList") is None:
            user_id = data["user_id"]
            raise Failed(f"IMDb Error: No public watchlist found for user '{user_id}'. " f"Ensure the watchlist exists and is set to public. " f"If your config uses a ur### ID, update it to the p.xxxxxxx format shown in your watchlist URL at imdb.com.")
        search_data = response_json["data"][step]["titleListItemSearch"]
        total = search_data["total"]
        limit = data["limit"]
        if limit < 1 or total < limit:
            limit = total
        remainder = limit % item_count
        if remainder == 0:
            remainder = item_count
        num_of_pages = math.ceil(int(limit) / item_count)
        end_cursor = search_data["pageInfo"]["endCursor"]
        imdb_ids.extend(n["listItem"]["id"] for n in search_data["edges"])
        if num_of_pages > 1:
            for i in range(2, num_of_pages + 1):
                start_num = (i - 1) * item_count + 1
                logger.ghost(f"Parsing Page {i}/{num_of_pages} {start_num}-{limit if i == num_of_pages else i * item_count}")
                json_obj["variables"]["after"] = end_cursor
                response_json = self._graph_request(json_obj)
                search_data = response_json["data"][step]["titleListItemSearch"]
                end_cursor = search_data["pageInfo"]["endCursor"]
                ids_found = [n["listItem"]["id"] for n in search_data["edges"]]
                if i == num_of_pages:
                    ids_found = ids_found[:remainder]
                imdb_ids.extend(ids_found)
        logger.exorcise()
        if not imdb_ids:
            raise Failed("IMDb Error: No IMDb IDs Found")
        if list_type == "list" and len(set(imdb_ids)) == limit and search_data["total"] == total:
            loaded_lists[list_key] = tuple(imdb_ids)
        return imdb_ids

    def _service_keywords(self, imdb_id):
        """Fetch keyword relevance data from the Kometa IMDb Service."""
        data = self._service_request(f"keywords/{imdb_id}", not_found_ok=True)
        if not data:
            return {}
        keywords = data.get("keywords") or {}
        return {k: tuple(v) if isinstance(v, list) else (0, 0) for k, v in keywords.items()}

    def _scrape_keywords(self, imdb_id, language):
        """Fallback: scrape keyword relevance data from IMDb's keywords page."""
        imdb_keywords = {}
        keywords = self._request(f"{base_url}/title/{imdb_id}/keywords", language=language, xpath="//td[@class='soda sodavote']")
        if not keywords:
            raise Failed(f"IMDb Error: No Item Found for IMDb ID: {imdb_id}")
        for k in keywords:
            name = k.xpath("div[@class='sodatext']/a/text()")[0]
            relevant = k.xpath("div[@class='did-you-know-actions']/div/a/text()")[0].strip()
            if "of" in relevant:
                result = re.search(r"(\d+) of (\d+).*", relevant)
                if result is not None:
                    imdb_keywords[name] = (int(result.group(1)), int(result.group(2)))
                else:
                    imdb_keywords[name] = (0, 0)
            else:
                imdb_keywords[name] = (0, 0)
        return imdb_keywords

    def keywords(self, imdb_id, language, ignore_cache=False):
        imdb_keywords = {}
        expired = None
        if self.cache and not ignore_cache:
            imdb_keywords, expired = self.cache.query_imdb_keywords(imdb_id, self.cache.expiration)
            if imdb_keywords and expired is False:
                return imdb_keywords

        if self._service_available:
            try:
                imdb_keywords = self._service_keywords(imdb_id)
                if imdb_keywords and logger:
                    logger.debug(f"IMDb keywords for {imdb_id} retrieved from Kometa IMDb Service")
            except Failed as e:
                self._service_unavailable(e)

        if not imdb_keywords:
            if logger:
                logger.debug(f"IMDb keywords for {imdb_id} falling back to scraping")
            imdb_keywords = self._scrape_keywords(imdb_id, language)

        if self.cache and not ignore_cache:
            self.cache.update_imdb_keywords(expired, imdb_id, imdb_keywords, self.cache.expiration)
        return imdb_keywords

    def _service_parental(self, imdb_id):
        data = self._service_request(f"parental/{imdb_id}", not_found_ok=True)
        if not data:
            return {}
        guide = data.get("parental_guide") or {}
        if not guide:
            return {}
        return {k: v for k, v in guide.items() if k in util.parental_types.values() and v}

    def _graphql_parental(self, imdb_id):
        gql = f'{{ title(id: "{imdb_id}") {{ parentsGuide {{ categories {{ category {{ text }} severity {{ text }} }} }} }} }}'
        response = self._graph_request({"query": gql}) or {}
        data = response.get("data") or {}
        title = data.get("title") or {}
        parents_guide = title.get("parentsGuide") or {}
        categories = parents_guide.get("categories") or []
        parental_dict = {}
        for cat in categories:
            cat_text = ((cat or {}).get("category") or {}).get("text", "")
            sev_text = ((cat or {}).get("severity") or {}).get("text", "")
            if cat_text in util.parental_types and sev_text:
                parental_dict[util.parental_types[cat_text]] = sev_text
        return parental_dict

    def _normalize_parental(self, parental_dict, imdb_id):
        if parental_dict:
            for _, v in util.parental_types.items():
                if v not in parental_dict:
                    parental_dict[v] = None
            return parental_dict
        raise Failed(f"IMDb Error: No Parental Guide Found for IMDb ID: {imdb_id}")

    def parental_guide(self, imdb_id, ignore_cache=False):
        parental_dict = {}
        expired = None
        if self.cache and not ignore_cache:
            parental_dict, expired = self.cache.query_imdb_parental(imdb_id, self.cache.expiration)
            if parental_dict and expired is False:
                return parental_dict

        if self._service_available:
            try:
                parental_dict = self._service_parental(imdb_id)
                if parental_dict and logger:
                    logger.debug(f"IMDb parental guide for {imdb_id} retrieved from Kometa IMDb Service")
            except Failed as e:
                self._service_unavailable(e)

        if not parental_dict:
            if logger:
                logger.debug(f"IMDb parental guide for {imdb_id} falling back to GraphQL")
            parental_dict = self._graphql_parental(imdb_id)

        parental_dict = self._normalize_parental(parental_dict, imdb_id)
        if self.cache and not ignore_cache:
            self.cache.update_imdb_parental(expired, imdb_id, parental_dict, self.cache.expiration)
        return parental_dict

    def _service_chart(self, chart, limit=None):
        """Fetch chart IMDb IDs from the Kometa IMDb Service."""
        # A limit of 0 is Kometa's "no limit" and is omitted so the service uses its default size.
        if limit:
            data = self._service_request(f"chart/{chart}", not_found_ok=True, params={"limit": limit})
        else:
            data = self._service_request(f"chart/{chart}", not_found_ok=True)
        if not data:
            return []
        return [item["tconst"] for item in data.get("results", []) if item.get("tconst")]

    def _chart_graphql(self, chart):
        """Fetch chart IMDb IDs directly via the GraphQL API (no HTML scraping needed)."""
        cfg = chart_graphql_map[chart]
        query_type = cfg["query"]

        if query_type == "chartTitles":
            gql = "{ chartTitles(chart: { chartType: %s }, first: %d) " "{ edges { node { id } } total } }" % (cfg["chartType"], cfg["first"])
            data = self._graph_request({"query": gql})["data"]
            return [edge["node"]["id"] for edge in data["chartTitles"]["edges"]]

        elif query_type == "boxOfficeWeekendChart":
            gql = "{ boxOfficeWeekendChart(limit: 50) { entries { title { id } } } }"
            data = self._graph_request({"query": gql})["data"]
            return [entry["title"]["id"] for entry in data["boxOfficeWeekendChart"]["entries"]]

        elif query_type == "topTrendingSetsPredefined":
            gql = "{ topTrendingSetsPredefined(first: %d, input: " "{ topTrendingSetPredefined: %s }) " "{ edges { node { item { ... on Title { id } } } } } }" % (cfg["first"], cfg["predefined"])
            data = self._graph_request({"query": gql})["data"]
            return [edge["node"]["item"]["id"] for edge in data["topTrendingSetsPredefined"]["edges"]]

        raise Failed(f"IMDb Error: Unknown GraphQL chart query type: {query_type}")

    def _ids_from_chart(self, chart, language):
        if chart not in chart_urls:
            raise Failed(f"IMDb Error: chart: {chart} not ")
        # Primary: Kometa IMDb Service
        if self._service_available:
            try:
                ids = self._service_chart(chart)
                if ids:
                    if logger:
                        logger.debug(f"IMDb Service chart query returned {len(ids)} IDs for {chart}")
                    return ids
            except Failed as e:
                self._service_unavailable(e)
            except Exception as e:
                if logger:
                    logger.debug(f"IMDb Service chart query error for {chart}: {e}")
        # Fallback: direct GraphQL API
        graphql_error: str | None = None
        if chart in chart_graphql_map:
            try:
                ids = self._chart_graphql(chart)
                if ids:
                    if logger:
                        logger.debug(f"GraphQL chart query returned {len(ids)} IDs for {chart}")
                    return ids
                graphql_error = "returned no IMDb IDs"
            except Exception as e:
                graphql_error = str(e)
                if logger:
                    logger.debug(f"GraphQL chart query error for {chart}: {e}")
        # Final fallback: HTML scraping via original xpath method
        try:
            script_results = self._request(f"{base_url}/{chart_urls[chart]}", language=language, xpath="//script[@id='__NEXT_DATA__']/text()")
        except ServiceError as e:
            raise ServiceError(f"IMDb Chart '{charts[chart]}' could not be loaded. {e}") from e
        if not script_results:
            message = f"IMDb Error: HTML fallback returned no chart data for {charts[chart]}"
            if graphql_error:
                message = f"{message} after GraphQL request failed: {graphql_error}"
            raise Failed(message)
        ids = [x.group(1) for x in re.finditer(r'"(tt\d+)"', script_results[0])]
        if not ids:
            raise Failed(f"IMDb Error: No IMDb IDs found in HTML fallback for {charts[chart]}")
        return ids

    def get_imdb_ids(self, method, data, language):
        if method == "imdb_id":
            logger.info(f"Processing IMDb ID: {data}")
            return [(data, "imdb")]
        elif method in ["imdb_list", "imdb_watchlist"]:
            logger.info(f"Processing IMDb {'List' if method == 'imdb_list' else 'Watchlist'}: {data['list_id' if method == 'imdb_list' else 'user_id']}")
            if data["limit"] > 0:
                logger.info(f"    Limit: {data['limit']}")
            if "sort_by" in data:
                logger.info(f"    Sort By: {data['sort_by']}")
            return [(i, "imdb") for i in self._pagination(data, "list" if method == "imdb_list" else "watchlist")]
        elif method == "imdb_chart":
            logger.info(f"Processing IMDb Chart: {charts[data]}")
            return [(_i, "imdb") for _i in self._ids_from_chart(data, language)]
        elif method == "imdb_award":
            if data["event_year"] not in ["all", "latest"] and len(data["event_year"]) == 1:
                event_slug = f"{data['event_year'][0]}/1" if "-" not in data["event_year"][0] else data["event_year"][0].replace("-", "/")
                logger.info(f"Processing IMDb Award: {base_url}/event/{data['event_id']}/{event_slug}/?ref_=ev_eh")
            else:
                logger.info(f"Processing IMDb Award: {data['event_id']}")
                logger.info(f"    event_year: {data['event_year']}")
            for k in ["award_filter", "category_filter", "winning"]:
                logger.info(f"    {k}: {data[k]}")
            return [(_i, "imdb") for _i in self._award(data)]
        elif method == "imdb_search":
            logger.info("Processing IMDb Search:")
            for k, v in data.items():
                logger.info(f"    {k}: {v}")
            return [(_i, "imdb") for _i in self._pagination(data, "search")]
        else:
            raise Failed(f"IMDb Error: Method {method} not supported")

    def _service_unavailable(self, error):
        self._service_available = False
        if logger:
            logger.warning(f"IMDb Service unavailable, falling back to TSV dataset: {error}")

    def _pending_ids(self, imdb_ids, loaded):
        pending = []
        seen = set()
        for imdb_id in imdb_ids or []:
            if not imdb_id or imdb_id in seen or imdb_id in loaded:
                continue
            seen.add(imdb_id)
            pending.append(imdb_id)
        return pending

    def _ratings_missing(self, imdb_ids):
        """Copy fresh rating rows into memory and return ids that still need a fetch.

        This reads the local cache only. It does not call Kometa Utilities.
        """
        pending = self._pending_ids(imdb_ids, self._direct_ratings)
        if not pending or self.cache is None:
            return pending
        fresh, missing = self.cache.query_imdb_ratings(pending, self.cache.expiration)
        self._direct_ratings.update(fresh)
        return missing

    def cache_library_ratings(self, imdb_ids):
        """Load IMDb direct ratings for these ids into the local cache.

        Rows still inside ``cache_expiration`` are reused. Missing and expired ids are
        requested together from Kometa Utilities ``POST /ratings`` (chunks of
        ``ratings_batch_max``) and then read back for the rest of the run. A service
        failure falls back to the IMDb TSV dataset for whatever is still unresolved.
        """
        missing = self._ratings_missing(imdb_ids)
        if not missing:
            return
        if not self._service_available:
            self._fill_ratings_from_tsv(missing)
            return
        if logger:
            logger.info(f"Caching {len(missing)} IMDb ratings")
        self._fetch_ratings_batch(missing)

    def _fetch_ratings_batch(self, imdb_ids):
        try:
            for start in range(0, len(imdb_ids), ratings_batch_max):
                chunk = imdb_ids[start : start + ratings_batch_max]
                stored = self._ratings_from_batch(chunk)
                if stored is None:
                    for imdb_id in chunk:
                        self._direct_ratings[imdb_id] = None
                    continue
                self._direct_ratings.update(stored)
                if self.cache is not None:
                    self.cache.update_imdb_ratings(stored, self.cache.expiration)
        except Failed as error:
            self._service_unavailable(error)
            unresolved = [imdb_id for imdb_id in imdb_ids if imdb_id not in self._direct_ratings]
            self._fill_ratings_from_tsv(unresolved)

    def _ratings_from_batch(self, imdb_ids):
        data = self._service_post("ratings", {"imdb_ids": imdb_ids})
        if not isinstance(data, dict):
            return None
        results = data.get("results")
        if not isinstance(results, dict):
            return None
        stored = {}
        for imdb_id in imdb_ids:
            row = results.get(imdb_id)
            stored[imdb_id] = row.get("averageRating") if isinstance(row, dict) else None
        return stored

    def _fill_ratings_from_tsv(self, imdb_ids):
        ratings = self.ratings if self.ratings else {}
        for imdb_id in imdb_ids:
            if imdb_id not in self._direct_ratings:
                self._direct_ratings[imdb_id] = ratings.get(imdb_id)

    def get_rating(self, imdb_id):
        """Return a rating already loaded for this run.

        Fresh cache rows are reused. An id that was not part of ``cache_library_ratings``
        is left unresolved so a later pass can send it with the rest of its ids.
        This does not call ``POST /ratings``.
        """
        if not imdb_id:
            return None
        if imdb_id not in self._direct_ratings:
            missing = self._ratings_missing([imdb_id])
            if missing and not self._service_available:
                self._fill_ratings_from_tsv(missing)
        return self._direct_ratings.get(imdb_id)

    def _genres_missing(self, imdb_ids):
        """Copy fresh genre rows into memory and return ids that still need a fetch.

        This reads the local cache only. It does not call Kometa Utilities.
        """
        pending = self._pending_ids(imdb_ids, self._direct_genres)
        if not pending or self.cache is None:
            return pending
        fresh, missing = self.cache.query_imdb_genres(pending, self.cache.expiration)
        self._direct_genres.update(fresh)
        return missing

    def cache_library_genres(self, imdb_ids):
        """Load IMDb genres for these ids into the local cache.

        Rows still inside ``cache_expiration`` are reused. Missing and expired ids are
        requested together from Kometa Utilities ``POST /genre`` (chunks of
        ``genres_batch_max``) and then read back for the rest of the run. A service
        failure falls back to the IMDb TSV dataset for whatever is still unresolved.
        """
        missing = self._genres_missing(imdb_ids)
        if not missing:
            return
        if not self._service_available:
            self._fill_genres_from_tsv(missing)
            return
        if logger:
            logger.info(f"Caching {len(missing)} IMDb genres")
        self._fetch_genres_batch(missing)

    def _fetch_genres_batch(self, imdb_ids):
        try:
            for start in range(0, len(imdb_ids), genres_batch_max):
                chunk = imdb_ids[start : start + genres_batch_max]
                stored = self._genres_from_batch(chunk)
                if stored is None:
                    for imdb_id in chunk:
                        self._direct_genres[imdb_id] = []
                    continue
                self._direct_genres.update(stored)
                if self.cache is not None:
                    self.cache.update_imdb_genres(stored, self.cache.expiration)
        except Failed as error:
            self._service_unavailable(error)
            unresolved = [imdb_id for imdb_id in imdb_ids if imdb_id not in self._direct_genres]
            self._fill_genres_from_tsv(unresolved)

    def _genres_from_batch(self, imdb_ids):
        data = self._service_post("genre", {"imdb_ids": imdb_ids})
        if not isinstance(data, dict):
            return None
        results = data.get("results")
        if not isinstance(results, dict):
            return None
        stored = {}
        for imdb_id in imdb_ids:
            stored[imdb_id] = self._genres_from_row(results.get(imdb_id))
        return stored

    def _genres_from_row(self, row):
        """Genres from one ``POST /genre`` result.

        Each result matches ``GET /genre/{id}`` (a ``genres`` list). A comma-separated
        string is accepted too, which is the shape previously returned by ``GET /title/{id}``.
        """
        if not isinstance(row, dict):
            return []
        genres = row.get("genres")
        if isinstance(genres, list):
            return [str(genre) for genre in genres if genre]
        if isinstance(genres, str):
            return [genre for genre in genres.split(",") if genre]
        return []

    def _fill_genres_from_tsv(self, imdb_ids):
        if not imdb_ids:
            return
        genres = self._basics_genres_for_fill(imdb_ids)
        if genres is None:
            return
        for imdb_id in imdb_ids:
            if imdb_id not in self._direct_genres:
                self._direct_genres[imdb_id] = genres.get(imdb_id, [])

    def _basics_genres_for_fill(self, imdb_ids):
        """Read title.basics for this fill.

        Inside a library operations pass the first read keeps the library ids plus these
        ids, and later reads in that pass reuse it. Outside that pass only these ids are
        read, and the dict is not kept. None means the read failed.
        """
        if isinstance(self._basics_ids, set):
            if self._genres is None:
                self._basics_ids.update(imdb_id for imdb_id in imdb_ids if imdb_id)
                genres = self._interface("basics")
                if genres is None:
                    return None
                self._genres = genres
            return self._genres
        if self._genres is not None:
            return self._genres
        previous = self._basics_ids
        self._basics_ids = {imdb_id for imdb_id in imdb_ids if imdb_id}
        try:
            return self._interface("basics")
        finally:
            self._basics_ids = previous

    def get_genres(self, imdb_id):
        """Return genres already loaded for this run.

        Fresh cache rows are reused. An id that was not part of ``cache_library_genres``
        is left unresolved so a later pass can send it with the rest of its ids.
        This does not call ``POST /genre``.
        """
        if not imdb_id:
            return []
        if imdb_id not in self._direct_genres:
            missing = self._genres_missing([imdb_id])
            if missing and not self._service_available:
                self._fill_genres_from_tsv(missing)
        genres = self._direct_genres.get(imdb_id)
        return genres if isinstance(genres, list) else []

    def get_episode_rating(self, imdb_id, season_num, episode_num, show_ids=None):
        """Return an episode's IMDb rating.

        ``show_ids`` are the IMDb ids of the library being processed. The dataset fallback
        uses them to keep only that library's shows in memory. Raises DatasetUnavailable when
        that fallback cannot be read, which is not the same as the episode having no rating.
        """
        if not imdb_id:
            return None
        season_num = str(season_num)
        episode_num = str(episode_num)
        if self._service_available:
            try:
                if imdb_id not in self._episode_ratings_cache:
                    self._episode_ratings_cache[imdb_id] = self._service_request(f"episode-ratings/{imdb_id}", not_found_ok=True)
                data = self._episode_ratings_cache[imdb_id]
                seasons = data.get("seasons", {}) if isinstance(data, dict) else {}
                season = seasons.get(season_num, {}) if isinstance(seasons, dict) else {}
                episode = season.get(episode_num, {}) if isinstance(season, dict) else {}
                return episode.get("averageRating") if isinstance(episode, dict) else None
            except Failed as e:
                self._service_unavailable(e)
        return self._episode_ratings_for(imdb_id, show_ids).get(season_num, {}).get(episode_num)

    @overload
    def _interface(self, interface: Literal["ratings"]) -> dict[str, str]: ...
    @overload
    def _interface(self, interface: Literal["basics"]) -> dict[str, list[str]] | None: ...

    def _interface(self, interface):
        if interface == "basics":
            return self._basics_dataset()
        gz = os.path.join(self.default_dir, f"title.{interface}.tsv.gz")
        tsv = os.path.join(self.default_dir, f"title.{interface}.tsv")

        if os.path.exists(gz):
            os.remove(gz)
        if os.path.exists(tsv):
            os.remove(tsv)

        logger.info(f"Downloading IMDb {interface} dataset...")
        self.requests.get_stream(f"https://datasets.imdbws.com/title.{interface}.tsv.gz", gz, "IMDb Interface")

        with open(tsv, "wb") as f_out:
            with gzip.open(gz, "rb") as f_in:
                shutil.copyfileobj(f_in, f_out)

        with open(tsv, "r", encoding="utf-8") as t:
            data = {line[0]: line[1] for line in csv.reader(t, delimiter="\t")}

        if os.path.exists(gz):
            os.remove(gz)
        if os.path.exists(tsv):
            os.remove(tsv)

        return data

    def _basics_dataset(self):
        """Stream title.basics.tsv.gz without writing the unpacked TSV.

        TV episodes, the header, short rows, and blank genres are skipped. When
        ``_basics_ids`` is a set, only those ids are kept; an empty set keeps nothing.
        A failed read logs one error and returns None. The gzip, a partial gzip, and a
        leftover unpacked TSV are removed.
        """
        gz = os.path.join(self.default_dir, "title.basics.tsv.gz")
        tsv = os.path.join(self.default_dir, "title.basics.tsv")
        self._remove_dataset_file(gz)
        self._remove_dataset_file(tsv)
        if logger:
            logger.info("Downloading IMDb basics dataset...")
        try:
            self.requests.get_stream("https://datasets.imdbws.com/title.basics.tsv.gz", gz, "IMDb Interface")
            return self._stream_basics(gz)
        except Exception as error:
            if logger:
                logger.error(f"IMDb Error: Failed to read title.basics.tsv.gz: {error}")
            return None
        finally:
            self._remove_dataset_file(gz)
            self._remove_dataset_file(tsv)

    def _stream_basics(self, gz_path):
        wanted = self._basics_ids if isinstance(self._basics_ids, set) else None
        data = {}
        with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                cols = line.rstrip("\r\n").split("\t")
                if len(cols) < 9 or cols[0] == "tconst" or cols[1] == "tvEpisode":
                    continue
                genres = cols[-1]
                if not genres or genres == "\\N":
                    continue
                imdb_id = cols[0]
                if wanted is not None and imdb_id not in wanted:
                    continue
                data[imdb_id] = genres.split(",")
        return data

    def _remove_dataset_file(self, path):
        try:
            os.remove(path)
        except OSError:
            pass

    @property
    def ratings(self):
        if self._ratings is None:
            self._ratings = self._interface("ratings")
        return self._ratings

    @property
    def genres(self):
        if self._genres is None:
            loaded = self._interface("basics")
            if loaded is not None:
                self._genres = loaded
        return self._genres if self._genres is not None else {}

    def _episode_ratings_for(self, imdb_id, show_ids):
        """Return ``{season: {episode: rating}}`` for a show, reading the datasets if it is not loaded yet.

        A show in ``show_ids`` is read together with the rest of ``show_ids``, so a library
        costs one read. Any other show reads every rated episode, which happens once per run.
        A failed read is not repeated: a failed library read covers that library's shows, and
        a failed full read covers only shows outside their library.
        """
        if imdb_id in self._episode_ratings or self._episode_ratings_complete:
            return self._episode_ratings.get(imdb_id, {})
        in_library = bool(show_ids) and imdb_id in show_ids
        # Checked before building the set below, since an outage repeats this for every episode.
        if imdb_id in self._episode_failed_shows if in_library else self._episode_full_read_failed:
            raise DatasetUnavailable("IMDb Error: Episode ratings are unavailable")
        wanted = {show_id for show_id in show_ids if show_id} if in_library else None
        loaded = self._load_episode_ratings(wanted)
        if loaded is None:
            if wanted is None:
                self._episode_full_read_failed = True
            else:
                self._episode_failed_shows.update(wanted)
            raise DatasetUnavailable("IMDb Error: Episode ratings are unavailable")
        if wanted is None:
            self._episode_ratings_complete = True
        else:
            # Shows without rated episodes are recorded too, so they are not read again.
            self._episode_ratings.update({show_id: {} for show_id in wanted})
        self._episode_ratings.update(loaded)
        return self._episode_ratings.get(imdb_id, {})

    def _load_episode_ratings(self, wanted):
        """Stream title.episode and return ``{show: {season: {episode: rating}}}``.

        Only shows in ``wanted`` are kept; None keeps every show. A failed read logs one
        error and returns None.
        """
        if logger:
            logger.info("Processing IMDb rating for episodes. This may take a while...")
        data = {}
        try:
            if wanted is None:
                ratings = self._ratings or {row[0]: row[1] for row in self._dataset_rows("ratings")}
                episodes = (row for row in self._dataset_rows("episode") if row[0] in ratings)
            else:
                episodes = [row for row in self._dataset_rows("episode") if row[1] in wanted]
                ratings = self._ratings or {}
                if episodes and not ratings:
                    episode_ids = {row[0] for row in episodes}
                    ratings = {row[0]: row[1] for row in self._dataset_rows("ratings") if row[0] in episode_ids}
            for episode_id, show_id, season_num, episode_num in episodes:
                if episode_id in ratings:
                    data.setdefault(show_id, {}).setdefault(season_num, {})[episode_num] = ratings[episode_id]
        except Exception as error:
            if logger:
                logger.error(f"IMDb Error: Failed to read episode ratings: {error}")
            return None
        return data

    def _dataset_rows(self, name):
        """Download a dataset and yield its rows from the gzip, without the header. The gzip is removed afterwards."""
        gz = os.path.join(self.default_dir, f"title.{name}.tsv.gz")
        self._remove_dataset_file(gz)
        self._remove_dataset_file(os.path.join(self.default_dir, f"title.{name}.tsv"))  # unpacked by older versions
        if logger:
            logger.info(f"Downloading IMDb {name} dataset...")
        try:
            self.requests.get_stream(f"https://datasets.imdbws.com/title.{name}.tsv.gz", gz, "IMDb Interface")
            with gzip.open(gz, "rt", encoding="utf-8") as handle:
                next(handle, None)
                for count, line in enumerate(handle, 1):
                    if logger and count % 250000 == 0:
                        logger.ghost(f"Processing IMDb {name} dataset: {count} rows")
                    yield line.rstrip("\r\n").split("\t")
            if logger:
                logger.exorcise()
        finally:
            self._remove_dataset_file(gz)

    def item_filter(self, imdb_info, filter_attr, modifier, filter_final, filter_data):
        if filter_attr == "imdb_keyword":
            mr = filter_data["minimum_relevant"]
            mv = filter_data["minimum_votes"]
            mp = filter_data["minimum_percentage"]
            attrs = [k for k, (r, v) in imdb_info.items() if r >= mr and v >= mv and r * 100 >= v * mp]
            if modifier == ".regex":
                has_match = False
                for reg in filter_data["keywords"]:
                    for name in attrs:
                        if re.compile(reg).search(name):
                            has_match = True
                if has_match is False:
                    return False
            elif modifier in [".count_gt", ".count_gte", ".count_lt", ".count_lte"]:
                test_number = len(attrs) if attrs else 0
                modifier = f".{modifier[7:]}"
                if test_number is None or util.is_number_filter(test_number, modifier, filter_data):
                    return False
            elif (not list(set(filter_data["keywords"]) & set(attrs)) and modifier == "") or (list(set(filter_data["keywords"]) & set(attrs)) and modifier == ".not"):
                return False
        return True

    # Award Methods

    @property
    def git_events_validation(self):
        if self._git_events_validation is None:
            self._git_events_validation = self.requests.get_yaml(f"{git_base}/event_validation.yml").data
        return self._git_events_validation

    def git_event(self, event_id):
        if event_id not in self._git_events:
            self._git_events[event_id] = self.requests.get_yaml(f"{git_base}/events/{event_id}.yml").data
        return self._git_events[event_id]

    def get_event_years(self, event_id):
        if event_id in self.git_events_validation:
            return True, self.git_events_validation[event_id]["years"]
        if event_id not in self._web_event_validation:
            self._web_event_validation[event_id] = []
            for year_data in self._request(f"{base_url}/event/{event_id}", page_props=True)["historyEventEditions"]:
                extra = "" if year_data["instanceWithinYear"] == 1 else f"-{year_data['instanceWithinYear']}"
                self._web_event_validation[event_id].append(f"{year_data['year']}{extra}")
        return False, self._web_event_validation[event_id]

    def get_event_names(self, event_id, event_years):
        award_names = []
        category_names = []
        for event_year in event_years:
            event_data = self.get_event_data(event_id, event_year)
            for award_name, categories in event_data.items():
                if award_name and award_name not in award_names:
                    award_names.append(award_name)
                for category_name in categories:
                    if category_name and category_name not in category_names:
                        category_names.append(category_name)
        return award_names, category_names

    def get_event_data(self, event_id, event_year):
        if event_id in self.git_events_validation:
            return self.git_event(event_id)[event_year]
        if event_id not in self._web_events or event_year not in self._web_events[event_id]:
            award_data = {}
            event_slug = f"{event_year}/1" if "-" not in event_year else event_year.replace("-", "/")
            for award in self._request(f"{base_url}/event/{event_id}/{event_slug}/?ref_=ev_eh", page_props=True)["edition"]["awards"]:
                award_name = award["text"].lower()
                if award_name not in award_data:
                    award_data[award_name] = {}
                for cat in award["nominationCategories"]["edges"]:
                    cat_name = award_name if cat["node"]["category"] is None else cat["node"]["category"]["text"].lower()
                    nominees = []
                    winners = []
                    for nom in cat["node"]["nominations"]["edges"]:
                        if "awardTitles" in nom["node"]["awardedEntities"]:
                            prop = "awardTitles"
                        elif "secondaryAwardTitles" in nom["node"]["awardedEntities"] and nom["node"]["awardedEntities"]["secondaryAwardTitles"]:
                            prop = "secondaryAwardTitles"
                        else:
                            prop = None
                        if prop:
                            for award_title in nom["node"]["awardedEntities"][prop]:
                                imdb_id = award_title["title"]["id"]
                                if imdb_id:
                                    nominees.append(imdb_id)
                                    if nom["node"]["isWinner"]:
                                        winners.append(imdb_id)

                    if nominees or winners:
                        if cat_name not in award_data[award_name]:
                            award_data[award_name][cat_name] = {"nominee": [], "winner": []}
                        for n in nominees:
                            if n not in award_data[award_name][cat_name]["nominee"]:
                                award_data[award_name][cat_name]["nominee"].append(n)
                        for w in winners:
                            if w not in award_data[award_name][cat_name]["winner"]:
                                award_data[award_name][cat_name]["winner"].append(w)
            if event_id not in self._web_events:
                self._web_events[event_id] = {}
            self._web_events[event_id][event_year] = award_data
        return self._web_events[event_id][event_year]

    def _award(self, data):
        final_list = []

        if data["event_id"] in self.git_events_validation:
            if data["event_year"] == "all":
                event_years = self.git_events_validation[data["event_id"]]["years"]
            elif data["event_year"] == "latest":
                event_years = self.git_events_validation[data["event_id"]]["years"][:1]
            else:
                event_years = data["event_year"]
        elif data["event_year"] == "latest":
            event_years = self.get_event_years(data["event_id"])[:1]
        else:
            event_years = data["event_year"][:1]

        for event_year in event_years:
            event_data = self.get_event_data(data["event_id"], event_year)
            for award, categories in event_data.items():
                if data["award_filter"] and award not in data["award_filter"]:
                    continue
                for cat in categories:
                    if data["category_filter"] and cat not in data["category_filter"]:
                        continue
                    final_list.extend(categories[cat]["winner" if data["winning"] else "nominee"])

        return final_list
