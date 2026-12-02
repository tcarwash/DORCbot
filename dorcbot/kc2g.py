import requests


def muf(grid_from, grid_to):
    response = requests.get(
        "https://prop.kc2g.com/api/ptp.json",
        params={"from_grid": grid_from, "to_grid": grid_to, "path": "both"},
        timeout=15,
    )
    response.raise_for_status()
    mofdata = response.json()
    if not isinstance(mofdata, list) or not mofdata or not isinstance(mofdata[0].get("metrics"), dict):
        raise ValueError("Invalid KC2G response")
    return mofdata[0]["metrics"]
