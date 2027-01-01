# Outreach location

Set HOME_ZIP (default 90045), LOCAL_VISIT_MAX_MILES (30, exclusive)
and REGIONAL_MAX_MILES (100, inclusive) in the environment before starting
the app or job. The defaults live in src/config.py. Keep the first threshold
below the second. The sender wording assumes an LA base.

Distances are straight-line miles between ZIP centers. Missing or unknown
ZIPs use a video call with no geographic introduction. The Google Sheet
continues to use is_local for visit eligibility.

The compressed CSV contains US ZIP, latitude and longitude without a header.
It is derived from the US postal index cached by pgeocode, with other columns
and incomplete records removed. Source [GeoNames](https://download.geonames.org/export/zip/)
under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

For the daily GitHub job set the same names as repository variables under
Settings → Secrets and variables → Actions → Variables. Leave them unset for
the defaults. For local runs set them in .env and restart the server.
