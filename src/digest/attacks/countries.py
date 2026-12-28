"""ISO 3166-1 alpha-2 countries with their continent.

The extractor is constrained to these codes (Ollama structured output), so
"USA", "U.S." and "United States" all count as one country on the dashboard.
"""

from __future__ import annotations

import re

CONTINENTS = {
    "AF": "Africa",
    "AN": "Antarctica",
    "AS": "Asia",
    "EU": "Europe",
    "NA": "North America",
    "OC": "Oceania",
    "SA": "South America",
}

# code|name|continent
_TABLE = """
AD|Andorra|EU
AE|United Arab Emirates|AS
AF|Afghanistan|AS
AG|Antigua and Barbuda|NA
AI|Anguilla|NA
AL|Albania|EU
AM|Armenia|AS
AO|Angola|AF
AQ|Antarctica|AN
AR|Argentina|SA
AS|American Samoa|OC
AT|Austria|EU
AU|Australia|OC
AW|Aruba|NA
AX|Åland Islands|EU
AZ|Azerbaijan|AS
BA|Bosnia and Herzegovina|EU
BB|Barbados|NA
BD|Bangladesh|AS
BE|Belgium|EU
BF|Burkina Faso|AF
BG|Bulgaria|EU
BH|Bahrain|AS
BI|Burundi|AF
BJ|Benin|AF
BL|Saint Barthélemy|NA
BM|Bermuda|NA
BN|Brunei|AS
BO|Bolivia|SA
BQ|Caribbean Netherlands|NA
BR|Brazil|SA
BS|Bahamas|NA
BT|Bhutan|AS
BW|Botswana|AF
BY|Belarus|EU
BZ|Belize|NA
CA|Canada|NA
CC|Cocos (Keeling) Islands|AS
CD|DR Congo|AF
CF|Central African Republic|AF
CG|Republic of the Congo|AF
CH|Switzerland|EU
CI|Côte d'Ivoire|AF
CK|Cook Islands|OC
CL|Chile|SA
CM|Cameroon|AF
CN|China|AS
CO|Colombia|SA
CR|Costa Rica|NA
CU|Cuba|NA
CV|Cape Verde|AF
CW|Curaçao|NA
CX|Christmas Island|AS
CY|Cyprus|EU
CZ|Czechia|EU
DE|Germany|EU
DJ|Djibouti|AF
DK|Denmark|EU
DM|Dominica|NA
DO|Dominican Republic|NA
DZ|Algeria|AF
EC|Ecuador|SA
EE|Estonia|EU
EG|Egypt|AF
EH|Western Sahara|AF
ER|Eritrea|AF
ES|Spain|EU
ET|Ethiopia|AF
FI|Finland|EU
FJ|Fiji|OC
FK|Falkland Islands|SA
FM|Micronesia|OC
FO|Faroe Islands|EU
FR|France|EU
GA|Gabon|AF
GB|United Kingdom|EU
GD|Grenada|NA
GE|Georgia|AS
GF|French Guiana|SA
GG|Guernsey|EU
GH|Ghana|AF
GI|Gibraltar|EU
GL|Greenland|NA
GM|Gambia|AF
GN|Guinea|AF
GP|Guadeloupe|NA
GQ|Equatorial Guinea|AF
GR|Greece|EU
GT|Guatemala|NA
GU|Guam|OC
GW|Guinea-Bissau|AF
GY|Guyana|SA
HK|Hong Kong|AS
HN|Honduras|NA
HR|Croatia|EU
HT|Haiti|NA
HU|Hungary|EU
ID|Indonesia|AS
IE|Ireland|EU
IL|Israel|AS
IM|Isle of Man|EU
IN|India|AS
IQ|Iraq|AS
IR|Iran|AS
IS|Iceland|EU
IT|Italy|EU
JE|Jersey|EU
JM|Jamaica|NA
JO|Jordan|AS
JP|Japan|AS
KE|Kenya|AF
KG|Kyrgyzstan|AS
KH|Cambodia|AS
KI|Kiribati|OC
KM|Comoros|AF
KN|Saint Kitts and Nevis|NA
KP|North Korea|AS
KR|South Korea|AS
KW|Kuwait|AS
KY|Cayman Islands|NA
KZ|Kazakhstan|AS
LA|Laos|AS
LB|Lebanon|AS
LC|Saint Lucia|NA
LI|Liechtenstein|EU
LK|Sri Lanka|AS
LR|Liberia|AF
LS|Lesotho|AF
LT|Lithuania|EU
LU|Luxembourg|EU
LV|Latvia|EU
LY|Libya|AF
MA|Morocco|AF
MC|Monaco|EU
MD|Moldova|EU
ME|Montenegro|EU
MF|Saint Martin|NA
MG|Madagascar|AF
MH|Marshall Islands|OC
MK|North Macedonia|EU
ML|Mali|AF
MM|Myanmar|AS
MN|Mongolia|AS
MO|Macao|AS
MP|Northern Mariana Islands|OC
MQ|Martinique|NA
MR|Mauritania|AF
MS|Montserrat|NA
MT|Malta|EU
MU|Mauritius|AF
MV|Maldives|AS
MW|Malawi|AF
MX|Mexico|NA
MY|Malaysia|AS
MZ|Mozambique|AF
NA|Namibia|AF
NC|New Caledonia|OC
NE|Niger|AF
NF|Norfolk Island|OC
NG|Nigeria|AF
NI|Nicaragua|NA
NL|Netherlands|EU
NO|Norway|EU
NP|Nepal|AS
NR|Nauru|OC
NU|Niue|OC
NZ|New Zealand|OC
OM|Oman|AS
PA|Panama|NA
PE|Peru|SA
PF|French Polynesia|OC
PG|Papua New Guinea|OC
PH|Philippines|AS
PK|Pakistan|AS
PL|Poland|EU
PM|Saint Pierre and Miquelon|NA
PR|Puerto Rico|NA
PS|Palestine|AS
PT|Portugal|EU
PW|Palau|OC
PY|Paraguay|SA
QA|Qatar|AS
RE|Réunion|AF
RO|Romania|EU
RS|Serbia|EU
RU|Russia|EU
RW|Rwanda|AF
SA|Saudi Arabia|AS
SB|Solomon Islands|OC
SC|Seychelles|AF
SD|Sudan|AF
SE|Sweden|EU
SG|Singapore|AS
SH|Saint Helena|AF
SI|Slovenia|EU
SK|Slovakia|EU
SL|Sierra Leone|AF
SM|San Marino|EU
SN|Senegal|AF
SO|Somalia|AF
SR|Suriname|SA
SS|South Sudan|AF
ST|São Tomé and Príncipe|AF
SV|El Salvador|NA
SX|Sint Maarten|NA
SY|Syria|AS
SZ|Eswatini|AF
TC|Turks and Caicos Islands|NA
TD|Chad|AF
TG|Togo|AF
TH|Thailand|AS
TJ|Tajikistan|AS
TL|Timor-Leste|AS
TM|Turkmenistan|AS
TN|Tunisia|AF
TO|Tonga|OC
TR|Turkey|AS
TT|Trinidad and Tobago|NA
TV|Tuvalu|OC
TW|Taiwan|AS
TZ|Tanzania|AF
UA|Ukraine|EU
UG|Uganda|AF
US|United States|NA
UY|Uruguay|SA
UZ|Uzbekistan|AS
VA|Vatican City|EU
VC|Saint Vincent and the Grenadines|NA
VE|Venezuela|SA
VG|British Virgin Islands|NA
VI|U.S. Virgin Islands|NA
VN|Vietnam|AS
VU|Vanuatu|OC
WF|Wallis and Futuna|OC
WS|Samoa|OC
XK|Kosovo|EU
YE|Yemen|AS
YT|Mayotte|AF
ZA|South Africa|AF
ZM|Zambia|AF
ZW|Zimbabwe|AF
"""

COUNTRIES: dict[str, tuple[str, str]] = {}
for _line in _TABLE.strip().splitlines():
    _code, _name, _continent = _line.split("|")
    COUNTRIES[_code] = (_name, _continent)

CODES: tuple[str, ...] = tuple(sorted(COUNTRIES))

# Spellings a model (or a headline) uses that are not the table's name.
_ALIASES = {
    "usa": "US", "u s": "US", "u s a": "US", "united states of america": "US", "america": "US",
    "uk": "GB", "u k": "GB", "britain": "GB", "great britain": "GB", "england": "GB",
    "scotland": "GB", "wales": "GB", "northern ireland": "GB",
    "russian federation": "RU", "korea": "KR", "republic of korea": "KR",
    "dprk": "KP", "democratic people s republic of korea": "KP",
    "iran islamic republic of": "IR", "czech republic": "CZ", "holland": "NL",
    "the netherlands": "NL", "uae": "AE", "emirates": "AE", "viet nam": "VN",
    "turkiye": "TR", "ivory coast": "CI", "cote d ivoire": "CI", "drc": "CD",
    "democratic republic of the congo": "CD", "congo": "CG", "burma": "MM",
    "swaziland": "SZ", "macau": "MO", "republic of china": "TW", "prc": "CN",
    "people s republic of china": "CN", "mainland china": "CN", "vatican": "VA",
}
_NON_WORD = re.compile(r"[^a-z]+")


def _key(text: str) -> str:
    folded = (text.lower().replace("é", "e").replace("ô", "o").replace("ç", "c")
              .replace("ã", "a").replace("å", "a"))
    return _NON_WORD.sub(" ", folded).strip()


_BY_NAME = {_key(name): code for code, (name, _) in COUNTRIES.items()}
_BY_NAME.update(_ALIASES)


def normalize_code(value: object) -> str | None:
    """An ISO alpha-2 code for a code or a country name; None if unknown."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) == 2 and text.upper() in COUNTRIES:
        return text.upper()
    return _BY_NAME.get(_key(text))


def name(code: str | None) -> str | None:
    return COUNTRIES[code][0] if code in COUNTRIES else None


def continent(code: str | None) -> str | None:
    return CONTINENTS[COUNTRIES[code][1]] if code in COUNTRIES else None
