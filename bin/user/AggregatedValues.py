#    Copyright (c) 2025 Rich Bell <bellrichm@gmail.com>
#
#    See the file LICENSE.txt for your full rights.
#

"""
Generate aggregated values for other extensions
"""

import configobj
import logging
import os
import pickle
import traceback
import weecfg
import weeutil
import weewx
import weewx.almanac
import weewx.defaults

from datetime import date, datetime, time, timedelta
from weeutil.weeutil import to_bool, to_float, to_int, TimeSpan
from weewx.engine import StdService

VERSION = "1.0.0"

# Time periods that can be turned on and off in [AggregatedValues]. Periods that are still running
# are calculated on every archive record, completed periods are cached and only recalculated when
# the day changes.
TIME_PERIODS = ["day", "yesterday", "month", "last_month", "year", "last_year", "alltime"]
RUNNING_PERIODS = ["day", "month", "year", "alltime"]

# Valid values for a field's period, see TimeSpanProvider
VALID_PERIODS = ["hour", "day", "yesterday", "week", "month", "last_month", "year", "last_year", "last3hours",
                 "last24hours", "last7days", "last31days", "last366days", "since", "alltime"]

# Almanac values added to the archive record, eg for the Inigo extension. Each is named
# after the almanac tag it comes from, eg $almanac.sun.rise is almanac_sun_rise, and maps to
# (body, attribute, unit group). A body of None is an attribute of the almanac itself.

# Values that only change once a day, or when the moon rises or sets or reaches a new or full
# moon, so they are cached
ALMANAC_CACHED_FIELDS = {
    "almanac_sun_rise": ("sun", "rise", "group_time"),
    "almanac_sun_set": ("sun", "set", "group_time"),
    "almanac_sun_transit": ("sun", "transit", "group_time"),
    "almanac_sun_visible": ("sun", "visible", "group_deltatime"),
    "almanac_sun_visible_change": ("sun", "visible_change", "group_deltatime"),
    "almanac_moon_rise": ("moon", "rise", "group_time"),
    "almanac_moon_set": ("moon", "set", "group_time"),
    "almanac_moon_next_rise": ("moon", "next_rising", "group_time"),
    "almanac_moon_next_set": ("moon", "next_setting", "group_time"),
    "almanac_next_full_moon": (None, "next_full_moon", "group_time"),
    "almanac_next_new_moon": (None, "next_new_moon", "group_time"),
}

# Values that change through the day, so they are calculated for every record
ALMANAC_RECORD_FIELDS = {
    "almanac_moon_phase": (None, "moon_phase", None),
    # The phase as a number, 0 new moon to 7 waning crescent, so reports and apps can show the
    # phase in their own language, eg with $almanac.moon_phases from a skin's language file
    "almanac_moon_index": (None, "moon_index", "group_count"),
    "almanac_moon_fullness": (None, "moon_fullness", "group_percent"),
}

# The cached values are recalculated once the first of these has passed
ALMANAC_NEXT_FIELDS = ["almanac_moon_next_rise", "almanac_moon_next_set", "almanac_next_full_moon", "almanac_next_new_moon"]

def resolve_obs_group(observation, agg_type):
    """
    Return the unit group for an aggregated observation, mirroring
    the logic weewx.xtypes.get_aggregate uses internally.

    - Most agg types (sum, avg, min, max, …) inherit the observation's group.
    - Time-based agg types (mintime, maxtime, …) override to group_time.
    """
    # agg_group maps agg types that produce a different group than the obs itself
    # e.g. {"mintime": "group_time", "maxtime": "group_time", "count": "group_count", ...}
    override_group = weewx.units.agg_group.get(agg_type)
    if override_group is not None:
        return override_group

    # Fall back to the observation's own group
    return weewx.units.obs_group_dict.get(observation)

def period_day(timestamp, since_hour=0):
    """
    Return the date of the day an archive record belongs to. A record stamped exactly on the
    boundary belongs to the day that's ending, the same as weeutil's archive spans.

    - since_hour 0: days run midnight to midnight and are dated by the day they start on.
    - since_hour set: days run since_hour to since_hour and are dated by the day they end on,
      the same as BoM rainfall, eg rain from 9am on the 24th to 9am on the 25th is the 25th.
    """
    dt = datetime.fromtimestamp(timestamp - 1)
    if since_hour and dt.time() >= time(since_hour):
        return dt.date() + timedelta(days=1)
    return dt.date()

# log = logging.getLogger(__name__)
def setup_logging(logging_level, config_dict):
    """ Setup logging for running in standalone mode."""
    if logging_level:
        weewx.debug = logging_level

    weeutil.logger.setup("AggregatedValues", config_dict)

class Logger:
    """ Manage the logging """
    def __init__(self):
        self.log = logging.getLogger(__name__)

    def logdbg(self, msg):
        """ log debug messages """
        self.log.debug(msg)

    def loginf(self, msg):
        """ log informational messages """
        self.log.info(msg)

    def logerr(self, msg):
        """ log error messages """
        self.log.error(msg)

class StrorageClassV2():

    def __init__(self):

        # The days the cached values were generated for, see period_day
        self.day = None
        self.since_day = None
        self.yesterday = None
        self.month = None
        self.last_month = None
        self.year = None
        self.last_year = None
        self.alltime = None
        self.config = None
        self.unit_system = None

class TimeSpanProvider:
    """ Manage the timespans. """
    def __init__(self, logger, week_start, since_hour, first_timestamp):
        self.logger = logger
        self.week_start = week_start
        self.period_timespans = {
            "hour": self.hour,
            "day": self.day,
            "yesterday": self.yesterday,
            "week": self.week,
            "month": self.month,
            "last_month": self.last_month,
            "year": self.year,
            "last_year": self.last_year,
            "last3hours": self.last3hours,
            "last24hours": self.last24hours,
            "last7days": self.last7days,
            "last31days": self.last31days,
            "last366days": self.last366days,
            "since": self.since,
            "alltime": self.alltime,
        }

        if not 0 <= since_hour <= 23:
            raise ValueError("since_hour must be between 0 and 23 or not set")

        self.since_hour = since_hour

        self.first_timestamp = first_timestamp

    def get_timespan(self, agg_dict, timestamp):
        """ Get a timespan for the interval and timstamp. """

        interval = agg_dict["period"]

        if interval == "since":
            return self.since(agg_dict, timestamp)

        return self.period_timespans[interval](timestamp)

    def hour(self, timestamp):
        """ Get a timespan for the hour. """
        return weeutil.weeutil.archiveHoursAgoSpan(timestamp)

    def day(self, timestamp):
        """ Get a timespan for the day. """
        return weeutil.weeutil.archiveDaySpan(timestamp)

    def yesterday(self, timestamp):
        """ Get a timespan for yesterday. """
        return weeutil.weeutil.archiveDaySpan(timestamp, 1)

    def week(self, timestamp):
        """ Get a timespan for the running week. """
        return weeutil.weeutil.archiveWeekSpan(timestamp, startOfWeek=self.week_start)

    def month(self, timestamp):
        """ Get a timespan for the running month. """
        return weeutil.weeutil.archiveMonthSpan(timestamp)

    def last_month(self, timestamp):
        """ Get a timespan for the previous month. """
        return weeutil.weeutil.archiveMonthSpan(timestamp, 1)

    def year(self, timestamp):
        """ Get a timespan for the running year. """
        return weeutil.weeutil.archiveYearSpan(timestamp)

    def last_year(self, timestamp):
        """ Get a timespan for the previous year. """
        return weeutil.weeutil.archiveYearSpan(timestamp, 1)

    def last3hours(self, timestamp):
        """ Get a timespan for the past 3 hours. """
        return TimeSpan(timestamp - 10800, timestamp)

    def last24hours(self, timestamp):
        """ Get a timespan for the last 24 hours. """
        return TimeSpan(timestamp - 86400, timestamp)

    def last7days(self, timestamp):
        """ Get a timespan for the last 7 days. """
        return self._last_n_days(7, timestamp)

    def last31days(self, timestamp):
        """ Get a timespan for the last 31 days. """
        return self._last_n_days(31, timestamp)

    def last366days(self, timestamp):
        """ Get a timespan for the last 366 days. """
        return self._last_n_days(366, timestamp)

    def alltime(self, timestamp):
        """ Get a timespan from the first record to the end of the day. """
        if self.first_timestamp is None:
            return self._last_n_days(36600, timestamp)

        # Starting on the first record and ending at midnight lets the daily summaries be used
        return TimeSpan(self.first_timestamp, self.day(timestamp).stop)

    def _last_n_days(self, days, timestamp):
        """ Get a TimeSpan for the last N days """
        return TimeSpan(timestamp - days * 86400, timestamp)

    def _since_span(self, first_day, last_day):
        """ Get a TimeSpan covering the days first_day to last_day, each ending at since_hour """
        # Local datetimes rather than adding seconds, so daylight saving changes are handled
        start = datetime.combine(first_day - timedelta(days=1), time(self.since_hour))
        stop = datetime.combine(last_day, time(self.since_hour))
        return TimeSpan(int(start.timestamp()), int(stop.timestamp()))

    def since(self, agg_dict, timestamp):
        """ Get a TimeSpan for days that start at since_hour instead of midnight """

        if to_bool(agg_dict.get("alltime", False)):
            return self.alltime(timestamp)

        if self.since_hour == 0:
            for period in ("yesterday", "week", "month", "last_month", "year", "last_year"):
                if to_bool(agg_dict.get(period, False)):
                    return self.period_timespans[period](timestamp)
            return self.day(timestamp)

        # Days are dated by the day they end on, and a month or year is the days dated within it.
        # This matches BoM, eg October is 9am on 30 September to 9am on 31 October.
        day = period_day(timestamp, self.since_hour)

        if to_bool(agg_dict.get("yesterday", False)):
            return self._since_span(day - timedelta(days=1), day - timedelta(days=1))

        if to_bool(agg_dict.get("week", False)):
            first = day - timedelta(days=(day.weekday() - self.week_start) % 7)
            return self._since_span(first, first + timedelta(days=6))

        if to_bool(agg_dict.get("month", False)):
            first = day.replace(day=1)
            next_month = (first + timedelta(days=32)).replace(day=1)
            return self._since_span(first, next_month - timedelta(days=1))

        if to_bool(agg_dict.get("last_month", False)):
            last = day.replace(day=1) - timedelta(days=1)
            return self._since_span(last.replace(day=1), last)

        if to_bool(agg_dict.get("year", False)):
            return self._since_span(date(day.year, 1, 1), date(day.year, 12, 31))

        if to_bool(agg_dict.get("last_year", False)):
            return self._since_span(date(day.year - 1, 1, 1), date(day.year - 1, 12, 31))

        return self._since_span(day, day)

class AlmanacProvider:
    """ Calculate almanac values, eg sunrise and moon phase, for the archive record. """
    def __init__(self, logger, stn_info):
        self.logger = logger
        # The same moon phase names reports use by default, eg "First quarter"
        moon_phases = weewx.defaults.defaults.get("Almanac", {}).get("moon_phases")
        self.moon_phases = weeutil.weeutil.option_as_list(moon_phases) if moon_phases else None
        self.latitude = stn_info.latitude_f
        self.longitude = stn_info.longitude_f
        self.altitude = weewx.units.convert(stn_info.altitude_vt, "meter")[0]

        # The date the cached values were calculated for, and the values
        self.day = None
        self.cached = None

        for field, (_, _, group) in {**ALMANAC_CACHED_FIELDS, **ALMANAC_RECORD_FIELDS}.items():
            if group is not None and weewx.units.obs_group_dict.get(field) is None:
                weewx.units.obs_group_dict[field] = group

    def get_values(self, record):
        """ Returns the almanac values for the record, or nothing if no almanac with rise and set times is available. """
        timestamp = record["dateTime"]

        # The same temperature and pressure (for refraction) that $almanac in a report uses
        temperature = 15.0
        pressure = 1010.0
        try:
            if record.get("outTemp") is not None:
                temperature = weewx.units.convert(weewx.units.as_value_tuple(record, "outTemp"), "degree_C")[0]
            if record.get("barometer") is not None:
                pressure = weewx.units.convert(weewx.units.as_value_tuple(record, "barometer"), "mbar")[0]
        except (KeyError, TypeError, ValueError):
            pass

        almanac = weewx.almanac.Almanac(timestamp, self.latitude, self.longitude, altitude=self.altitude,
                                        temperature=temperature, pressure=pressure, moon_phases=self.moon_phases)

        # Without Skyfield (or PyEphem) ready only sunrise, sunset and the moon phase are available,
        # eg while Skyfield loads after a restart. Leave the values out and try again next record.
        if not almanac.hasExtras:
            self.logger.logdbg("No almanac with rise and set times is available yet, skipping almanac values")
            return {}

        # A report's $almanac uses the calendar date of the record, so a record stamped at
        # midnight gets the new day's sunrise
        day = datetime.fromtimestamp(timestamp).date()
        next_passed = self.cached is not None and \
            any(self.cached.get(field) is not None and timestamp >= self.cached[field] for field in ALMANAC_NEXT_FIELDS)

        if self.cached is None or self.day != day or next_passed:
            values, failed = self._calculate(almanac, ALMANAC_CACHED_FIELDS)
            # Don't cache partial results, so failed values are retried on the next record
            self.cached = None if failed else values
            self.day = day
        else:
            values = self.cached

        record_values, _ = self._calculate(almanac, ALMANAC_RECORD_FIELDS)

        return {**values, **record_values}

    def _calculate(self, almanac, fields):
        """ Returns the values of the fields, and whether any failed. """
        values = {}
        failed = False
        for field, (body, attribute, _) in fields.items():
            try:
                source = getattr(almanac, body) if body else almanac
                value = getattr(source, attribute)
                # Some, eg visible_change, are methods
                if callable(value):
                    value = value()
                if isinstance(value, weewx.units.ValueHelper):
                    value = value.raw
                # Skyfield returns numpy numbers, store plain ones
                if value is not None and not isinstance(value, str):
                    value = int(value) if attribute in ("moon_fullness", "moon_index") else float(value)
                values[field] = value
            except Exception as exception:
                self.logger.logerr(f"Almanac value '{field}' ({body + '.' if body else ''}{attribute}) failed: {exception}")
                values[field] = None
                failed = True

        return values, failed

class AggregatedValuesService(StdService):
    """ A service to publish WeeWX loop and/or archive data to MQTT. """
    def __init__(self, engine, config_dict):
        super().__init__(engine, config_dict)

        self.version = "1.0.0"

        self.storage = None

        self.logger = Logger()

        self.engine = engine

        self.config_dict = config_dict

        self.process_config_dict(config_dict)

        self.logger.loginf(f"AggregatedValues version: {self.version}")

        service_dict = config_dict.get("AggregatedValues", {})

        self.since_hour = int(service_dict.get("since_hour", 0))

        binding = "wx_binding"
        StdArchive = self.config_dict.get("StdArchive")
        if StdArchive is not None:
            tmp = StdArchive.get("data_binding")
            if tmp is not None:
                binding = tmp

        #binding = "wx_binding_sqlite"

        self.logger.loginf(f"Binding set to {binding}")

        self.binding = binding

        #self.logger.logdbg(f"service_dict is {service_dict}")

        self.enable = to_bool(service_dict.get("enable", True))
        if not self.enable:
            self.logger.loginf("Not enabled, exiting.")
            return

        self.time_periods = [timeperiod for timeperiod in TIME_PERIODS if to_bool(service_dict.get(timeperiod, True))]
        self.logger.loginf(f"Enabled time periods: {', '.join(self.time_periods)}")

        self.fields = self.configure_fields(service_dict)

        self.logger.loginf(f"Configured fields: {', '.join(self.fields)}")

        # Almanac values, eg sunrise and moon phase, so reports and other extensions (eg Inigo) don't
        # need to calculate them. Always added, they're cheap once cached.
        self.almanac = AlmanacProvider(self.logger, self.engine.stn_info)
        self.logger.loginf(f"Almanac values: {', '.join([*ALMANAC_CACHED_FIELDS, *ALMANAC_RECORD_FIELDS])}")

        self.check_fields(config_dict)

        # Fingerprint of the config the cached values were generated from, so
        # stale values are discarded when fields are added, removed or changed.
        self.config_fingerprint = {
            "since_hour": self.since_hour,
            "time_periods": self.time_periods,
            "fields": {field: dict(field_dict) for field, field_dict in self.fields.items()},
        }

        #self.logger.loginf(f"self.fields: {self.fields}")

        cache_dir = service_dict.get("cache_dir", None)
        if cache_dir is None:
            cache_dir = os.path.join(config_dict.get("WEEWX_ROOT", "/etc/weewx"), "AggregatedValues")
        os.makedirs(cache_dir, exist_ok=True)

        self.pickle_filename = os.path.join(cache_dir, "cache.pkl")
        self.logger.loginf(f"Pickle filename set to {self.pickle_filename}")

        self.load_pickle()

        self.bind(weewx.NEW_ARCHIVE_RECORD, self.new_archive_record)

    def load_pickle(self):
        self.logger.logdbg(f"Attempting to load cached data from {self.pickle_filename}")

        if os.path.exists(self.pickle_filename):
            try:
                with open(self.pickle_filename, "rb") as f:

                    ret = pickle.load(f)

                    if isinstance(ret, StrorageClassV2):
                        if getattr(ret, "config", None) == self.config_fingerprint:
                            self.storage = ret
                        else:
                            self.logger.loginf("Config has changed since the cache was saved, discarding cached data")

            except Exception as e:
                self.storage = None

        if self.storage is None:
            self.storage = StrorageClassV2()
            self.storage.config = self.config_fingerprint
            self.save_pickle()

    def save_pickle(self):
        self.logger.logdbg(f"Attempting to save cached data to {self.pickle_filename}")

        try:
            with open(self.pickle_filename, "wb") as f:
                pickle.dump(self.storage, f)
        except Exception as e:
            self.logger.logerr(f" Error!, e: {str(e)}")

    def process_config_dict(self, config_dict):

        try:
            root_dict = weeutil.startup.extract_roots(config_dict)
            if root_dict is not None:
                ext_dir = root_dict.get("EXT_DIR", None)
                if ext_dir is not None:
                    ext_cache_dir = os.path.join(ext_dir, "AggregatedValues")
                    _, installer = weecfg.get_extension_installer(ext_cache_dir)
                    self.version = installer.get("version", "1.0.0")

        except Exception as e:
            self.logger.logerr(f"Error! Unable to get extension version, e: {str(e)}")

    def check_fields(self, config_dict):
        """ Log an error for configurations that would silently add nothing to the archive record """

        # Field sections outside [AggregatedValues], eg [outTemp_max] instead of [[outTemp_max]], or
        # fields placed above the [AggregatedValues] line, end up in a different section
        def find_misplaced(section, path):
            for name in section.sections:
                if path == [] and name == "AggregatedValues":
                    continue
                subsection = section[name]
                if "observation" in subsection and "aggregation" in subsection and "period" in subsection:
                    location = "".join(f"[{'[' * depth}{part}{']' * depth}]" for depth, part in enumerate(path + [name]))
                    self.logger.logerr(f"Error! Found a field {location} outside of [AggregatedValues]. Fields must be "
                                       f"sub-sections of [AggregatedValues] using double brackets, eg [[{name}]]")
                find_misplaced(subsection, path + [name])

        find_misplaced(config_dict, [])

        if not self.fields:
            self.logger.logerr("Error! No fields are configured, only almanac values will be added to the archive record. "
                               "Fields must be sub-sections of [AggregatedValues] using double brackets, eg [[outTemp_max]]")
        elif not self.time_periods and all(field_dict["period"] in ("day", "since") for field_dict in self.fields.values()):
            self.logger.logerr("Error! All time periods (day, yesterday, month, last_month, year, last_year, alltime) are "
                               "set to false, nothing will be added to the archive record")

    def configure_fields(self, service_dict):
        """ Configure the fields """

        fields = {}
        for field in service_dict.sections:

            if not field:
                # skip blank fields
                continue

            field_dict = service_dict.get(field, {})
            ignore = to_bool(field_dict.get("ignore", False))
            if ignore:
                self.logger.loginf(f"Field '{field}' has ignore = true, skipping...")
                continue

            observation = field_dict.get("observation")
            if observation is None:
                self.logger.logerr(f"Error! Field '{field}' doesn't have an observation set, skipping...")
                continue

            aggregation = field_dict.get("aggregation")
            if aggregation is None:
                self.logger.logerr(f"Error! Field '{field}' doesn't have an aggregation set, skipping...")
                continue

            period = field_dict.get("period")
            if period is None:
                self.logger.logerr(f"Error! Field '{field}' doesn't have a period set, skipping...")
                continue

            if period not in VALID_PERIODS:
                self.logger.logerr(f"Error! Field '{field}' has an invalid period '{period}', valid values are: {', '.join(VALID_PERIODS)}, skipping...")
                continue

            resolved_group = resolve_obs_group(observation, aggregation)
            if resolved_group is None:
                self.logger.logerr(f"Error! Field '{field}' has observation '{observation}' and aggregation '{aggregation}' but the group type can't be resolved, skipping...")
                continue

            #self.logger.logdbg(f"{observation} with {aggregation} resolved to {resolved_group}")

            # day and since fields are output once per enabled time period, eg day_outTemp_max,
            # other periods (eg last3hours) are output once, using the field name
            if period in ("day", "since"):
                output_names = [timeperiod + "_" + field for timeperiod in self.time_periods]
            else:
                output_names = [field]

            for output_name in output_names:
                if weewx.units.obs_group_dict.get(output_name) is None:
                    #self.logger.logdbg(f"Set '{output_name}' to be in {resolved_group}")
                    weewx.units.obs_group_dict[output_name] = resolved_group

            # A plain dict, a configobj Section keeps a reference to the whole config
            fields[field] = dict(field_dict)

        return fields

    def generate_records(self, dateTime, unit_system, timeperiod="day"):
        """ Returns the aggregated values in unit_system, and whether any aggregation failed. """

        new_record = {}
        failed = False
        # Use the engine's shared, cached manager rather than opening a new
        # connection. The engine owns it, so it must not be closed here.
        manager = self.engine.db_binder.get_manager(self.binding)
        timespan_provider = TimeSpanProvider(self.logger, self.engine.stn_info.week_start, \
                                             self.since_hour, manager.firstGoodStamp())

        for field in self.fields:

            output_name = field
            time_span = None

            try:
                # Fields are flat, so a shallow copy is enough. A deep copy of a configobj Section
                # copies the whole config, which took seconds for every archive record.
                field_dict = dict(self.fields[field])

                period = field_dict["period"]
                agg = field_dict["aggregation"]
                conversion_type = field_dict.get("conversion_type")

                output_name = field
                if timeperiod is None:
                    # Only fields with their own fixed period, eg last3hours
                    if period in ("day", "since"):
                        continue
                else:
                    if period == "day":
                        field_dict["period"] = timeperiod
                        output_name = timeperiod + "_" + field
                        #self.logger.logdbg(f"output_name: {output_name}")
                    elif period == "since":
                        field_dict[timeperiod] = True
                        output_name = timeperiod + "_" + field
                        #self.logger.logdbg(f"output_name: {output_name}")
                    else:
                        continue

                time_span = timespan_provider.get_timespan(field_dict, dateTime)

                vt = weewx.xtypes.get_aggregate(field_dict["observation"], time_span, agg, manager)

                # Values must be in the same unit system as the archive record they're added to
                converted_vt = weewx.units.convertStd(vt, unit_system)

                #self.logger.logdbg(f"converted_vt: {converted_vt}")

                new_record[output_name] = converted_vt.value

                if period == "day" and field_dict["observation"] == "wind" and agg.endswith("dir"):
                    if converted_vt.value is not None:
                        vh = weewx.units.ValueHelper(converted_vt)
                        new_record[output_name + "_str"] = vh.ordinal_compass()
                    else:
                        new_record[output_name + "_str"] = "N/A"

                if conversion_type == "integer":
                    if new_record[output_name] is not None:
                        new_record[output_name] = to_int(new_record[output_name])
                    else:
                        new_record[output_name] = 0

                elif conversion_type == "float":
                    if new_record[output_name] is not None:
                        new_record[output_name] = to_float(new_record[output_name])
                    else:
                        new_record[output_name] = 0

            except Exception as exception:
                # chain=False leaves out unrelated exceptions WeeWX was handling when the
                # archive record was generated, eg BreakLoop and genArchiveRecords not implemented
                tb = "".join(traceback.format_exception(type(exception), exception, exception.__traceback__, chain=False))
                self.logger.logerr(f"Aggregation failed for '{output_name}' (observation: {self.fields[field].get('observation')}, "
                                   f"aggregation: {self.fields[field].get('aggregation')}, timespan: {time_span}): {exception}\n{tb}")
                # Unknown types/aggregations will never succeed, so only retry other errors (eg database errors)
                if not isinstance(exception, (weewx.UnknownType, weewx.UnknownAggregation, weewx.CannotCalculate)):
                    failed = True

        return new_record, failed

    def new_archive_record(self, event):
        record = event.record

        # Cached values are recalculated when either kind of day changes, at midnight and at since_hour
        day = period_day(record["dateTime"])
        since_day = period_day(record["dateTime"], self.since_hour)
        should_reset = (getattr(self.storage, "day", None), getattr(self.storage, "since_day", None)) != (day, since_day)
        self.logger.logdbg(f"day: {day}, since_day: {since_day}, should_reset: {should_reset}")

        # Cached values are in the unit system of the record they were generated for
        unit_system = record["usUnits"]
        if getattr(self.storage, "unit_system", None) != unit_system:
            self.logger.loginf(f"Unit system changed to {weewx.units.unit_nicknames.get(unit_system, unit_system)}, recalculating cached data")
            should_reset = True
            self.storage.unit_system = unit_system

        # Fields with their own fixed period, eg last3hours, are calculated on every record
        fixed_period, _ = self.generate_records(record["dateTime"], unit_system, None)
        new_values = [fixed_period]

        for timeperiod in TIME_PERIODS:
            if timeperiod not in self.time_periods:
                if timeperiod not in RUNNING_PERIODS:
                    setattr(self.storage, timeperiod, None)
                continue

            # Running periods change with every record, so caching them would leave out
            # everything since the last reset, eg the rain since midnight in month_rain_sum
            if timeperiod in RUNNING_PERIODS:
                values, _ = self.generate_records(record["dateTime"], unit_system, timeperiod)
                new_values.append(values)
                continue

            values = getattr(self.storage, timeperiod)

            if should_reset or values is None:
                values, failed = self.generate_records(record["dateTime"], unit_system, timeperiod)

                # Don't cache partial results, so failed aggregations are retried on the next record
                setattr(self.storage, timeperiod, None if failed else values)

            new_values.append(values)

        self.storage.day = day
        self.storage.since_day = since_day

        try:
            new_values.append(self.almanac.get_values(record))
        except Exception as exception:
            tb = "".join(traceback.format_exception(type(exception), exception, exception.__traceback__, chain=False))
            self.logger.logerr(f"Almanac values failed: {exception}\n{tb}")

        for records in new_values:
            for key in records.keys():
                record[key] = records[key]

        self.logger.logdbg(f"Added to archive record: {', '.join(sorted(key for records in new_values for key in records))}")

        self.save_pickle()

    def shutDown(self):
        """Run when an engine shutdown is requested."""
        self.save_pickle()
        self.logger.loginf("Shutdown initiatead")
