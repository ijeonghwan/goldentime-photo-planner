"""Tool 모음. import 하면 REGISTRY 에 등록된다."""
from app.tools.base import REGISTRY, ToolContext, current_context, use_context  # noqa: F401
from app.tools import air, astro, calendar, dates, guide, places, route, spots, tide, weather  # noqa: F401,E402  (등록용 import)

resolve_date = dates.resolve_date
search_spots = spots.search_spots
search_photo_guide = guide.search_photo_guide
add_to_calendar = calendar.add_to_calendar
list_calendar_events = calendar.list_calendar_events
get_air_quality = air.get_air_quality
get_tide_extremes = tide.get_tide_extremes
geocode_place = places.geocode_place
get_travel_time = route.get_travel_time
get_sun_moon_times = astro.get_sun_moon_times
get_moon_phase = astro.get_moon_phase
get_sky_forecast = weather.get_sky_forecast
