import json

from aiohttp import web
from cbpi.api import request_mapping
from cbpi.controller.strike_controller import StrikeRefused
from cbpi.utils import json_dumps


class StrikeHttpEndpoints:
    """The strike water helper's endpoints (StrikeController), under /step2 with the steps' own: one prefix holds one
    set of routes, so StepHttpEndpoints takes these on.

    GET /step2/strike is the state, which every screen also hears on the websocket topic "strike". The commands answer
    200 with what was applied and the state; a refusal changes nothing and answers 400, 409 or 503 with the reason in
    "error", and every 409 but recipe_changed carries the state too. recipe_changed is START's refusal exactly:
    {"error", "name", "steps"}."""

    @staticmethod
    def _strike_answer(data, status=200):
        return web.json_response(data=data, status=status, dumps=json_dumps)

    @staticmethod
    async def _strike_body(request):
        """The request's JSON object, or None when it isn't one."""
        try:
            raw = await request.read()
            data = json.loads(raw) if raw.strip() else None
        except ValueError:  # not JSON, or not UTF-8
            return None
        return data if isinstance(data, dict) else None

    async def _strike_do(self, command, *args):
        try:
            return self._strike_answer(await command(*args))
        except StrikeRefused as refused:
            return self._strike_answer(refused.body(), status=refused.status)

    @request_mapping(path="/strike", method="GET", auth_required=False)
    async def http_strike_state(self, request):
        """
        ---
        description: The strike water helper - USE for the loaded recipe, the numbers it is worked out from and where each comes from, the forecasts for the strikes the brew-day screen shows, and whether CraftBeerPi is working USE out again; the strike in use (strike - value, from beersmith, yours, adjusted, check or rest, BeerSmith's figure, the dough-in MashIn's pre-heat, whether the malt has been asked for, a pre-heat stalled short, the range set takes and the heat balance's figures) CraftBeerPi's forecast as a check on it (check - landing, note, within, use); and the check on it for the grain as it is today (grain_check, null with no recipe's steps - by grain, misses, what it lacks in order (rest, mash_water, grain_weight, strike, probe, room), the grain at the boil kettle's probe less its offset, BeerSmith's own grain temperature (the recipe's), the one the strike in use allows for, way (under or over, the way the grain puts the mash off the rest), which of the two the grain is said against, where BeerSmith's balance lands the mash with it and how far off the rest, whether that is more than within the way it misses (within - under 2 F (1.1 C), over 0.5 F (0.3 C), as the HERMS heats and never cools), adjust, the strike for this grain (BeerSmith's sum with the probe's grain), only then and before the water moves, and adjusted_for, the grain ADJUST was pressed for while its strike is in use). The same object as the websocket topic strike. See the strike water API contract for every field.
        tags:
        - Step
        responses:
            "200":
                description: the state
        """
        return self._strike_answer(self.cbpi.strike.get_state())

    @request_mapping(path="/strike", method="POST", auth_required=False)
    async def http_strike_use(self, request):
        """
        ---
        description: ADJUST STRIKE TO (adjust), USE, BACK TO, the brewer's own strike (set) or BeerSmith's again (beersmith). adjust sets the strike for the grain at grain (the figure the screen showed, the boil kettle's probe less its offset) as USE does, before the strike water moves - temp must be the strike BeerSmith's sum gives for that grain with the figures now, the state's grain_check.adjust when it is the probe's now - logs "Strike adjusted to X for G grain, was Y", and the strike is tagged adjusted while it holds, the grain kept with it (grain_check.adjusted_for). USE sets the strike water step's Temp, BrewStart's Ready_Temp while it hasn't handed on, and the HLT's target while the strike water step heats it - by hand, the HLT's target - and keeps the strike water before the first USE for BACK TO, which puts it back. USE takes the old box's USE (from the rest up to it) or the check's (the state's check.use), and the strike is tagged check while it holds. set (temp, from the rest to MashInStep's limits over it, the state's strike.range) and beersmith (no temp) write as USE does until the strike water has moved; after that they are kept for the brew day and move only the dough-in MashIn's pre-heat (strike.mashin); from the ask for the malt on they are refused. A BrewStart that heats the HLT itself (BrewStart 1.3.0 on: Ready by, and from 1.3.0.post7 Start at and a blank Timing too) is the strike water step when the recipe has no other, its Ready_Temp the strike water's temperature.
        tags:
        - Step
        parameters:
        - in: body
          name: body
          required: true
          schema:
            type: object
            properties:
              do:
                type: string
              temp:
                type: number
              grain:
                type: number
              plan:
                type: string
              steps:
                type: array
                items:
                  type: string
        responses:
            "200":
                description: what was applied ({do, to, from, by, changed}, and for set and beersmith mashin, the pre-heat now), and the state
            "400":
                description: bad_body (with adjust, also a grain no room has), too_hot (adjust, USE, BACK TO) or out_of_range (set, beersmith; with low and high)
            "409":
                description: recipe_changed, off, moved (adjust, USE, BACK TO), missing, adjust_changed (with to, the strike for that grain with the figures now), plan_changed, back_changed, asked (set, beersmith, once the malt has been asked for) or no_beersmith - nothing changed
        """
        body = await self._strike_body(request)
        return await self._strike_do(self.cbpi.strike.strike, body)

    @request_mapping(path="/strike/water", method="POST", auth_required=False)
    async def http_strike_water(self, request):
        """
        ---
        description: All the water in the HLT, strike and sparge - BrewStart's Volume, in its Volume_Unit, or by hand the brew day's figure. Water less than the strike water (the mash water), or that leaves the HLT less than covers its element and coil once the strike water has gone (the state's inputs.least), is kept, and the answer's warning says so.
        tags:
        - Step
        parameters:
        - in: body
          name: body
          required: true
          schema:
            type: object
            properties:
              vol:
                type: number
              steps:
                type: array
                items:
                  type: string
        responses:
            "200":
                description: what was applied, with the Campden tablets BrewStart gives for it; warning, the state's hlt_under where the HLT water is less than the mash water ({what, hlt, mash, unit, says}), else its hlt_low where the figures leave the HLT less than covers its element and coil ({what, left, least, least_from, unit, says}), else null, and null while WATER_LEVEL_WARNINGS is No; and the state
            "400":
                description: bad_body
            "409":
                description: recipe_changed, or off with nothing loaded
        """
        body = await self._strike_body(request)
        return await self._strike_do(self.cbpi.strike.set_water, body)

    @request_mapping(path="/strike/grain", method="POST", auth_required=False)
    async def http_strike_grain(self, request):
        """
        ---
        description: The grain's temperature given - BrewStart's Grain_Temp, for BrewStart's own use, or by hand the brew day's figure. null blanks it. The strike water forecast never takes it - the grain is at the boil kettle's probe less its offset, always. place keeps Brew Day's answer to where the grain spent the night for this brew, as inputs.grain_place shows it - a figure is indoors, and null with place garage the garage; null without place answers nothing, an earlier garage staying and an earlier indoors going.
        tags:
        - Step
        parameters:
        - in: body
          name: body
          required: true
          schema:
            type: object
            properties:
              grain:
                type: number
              place:
                type: string
                enum: [garage, indoors]
              steps:
                type: array
                items:
                  type: string
        responses:
            "200":
                description: what was applied, and the state
            "400":
                description: bad_body (a place that isn't garage or indoors, garage with a figure, indoors without one) or out_of_range
            "409":
                description: recipe_changed, or off with nothing loaded
        """
        body = await self._strike_body(request)
        return await self._strike_do(self.cbpi.strike.set_grain, body)

    @request_mapping(path="/strike/recipe", method="POST", auth_required=False)
    async def http_strike_recipe(self, request):
        """
        ---
        description: The recipe's figures, given on Brew Day where BeerSmith's are missing or changed in the recipe editor - the grain weight in the state's mass_unit, and the strike water to the mash tun (the mash water) in its vol_unit, either or both. Kept with the loaded recipe, in its mash_numbers, named in its typed and taken out of its lacks, so they're never taken for BeerSmith's. A figure BeerSmith gave is refused, unless edit is true - then BeerSmith's own is kept for back, which puts it back; a figure given the same as BeerSmith's own is BeerSmith's again. A MashInStep still to come has its own copy of a figure given cleared, so it reads the recipe's.
        tags:
        - Step
        parameters:
        - in: body
          name: body
          required: true
          schema:
            type: object
            properties:
              grain:
                type: number
              strike_vol:
                type: number
              edit:
                type: boolean
              back:
                type: array
                items:
                  type: string
              steps:
                type: array
                items:
                  type: string
        responses:
            "200":
                description: what was applied (with back, the figures put back to BeerSmith's own); warning, the state's hlt_under where the mash water is more than the HLT water ({what, hlt, mash, unit, says}), else its hlt_low where the figures leave the HLT less than covers its element and coil ({what, left, least, least_from, unit, says}), else null, and null while WATER_LEVEL_WARNINGS is No - mash water that does either is kept; and the state
            "400":
                description: bad_body, or out_of_range (with what, low and high)
            "409":
                description: recipe_changed, off with nothing loaded, beersmith - the recipe has BeerSmith's own figure for it - or no_beersmith - there's no BeerSmith figure to go back to
        """
        body = await self._strike_body(request)
        return await self._strike_do(self.cbpi.strike.set_recipe, body)

    @request_mapping(path="/strike/suggest", method="GET", auth_required=False)
    async def http_strike_suggest(self, request):
        """
        ---
        description: A suggestion for the recipe's grain weight and mash water where it has none of its own, from BeerSmith's data - the recipe's kept BeerSmith file, else another Recipe Book recipe of the same name with a grain bill within 2%, else (the mash water) the kept file's water-to-grain ratio times the grain weight. Nothing is saved. Without file, the loaded recipe; with file, that Recipe Book recipe.
        tags:
        - Step
        parameters:
        - name: file
          in: query
          required: false
          type: string
        responses:
            "200":
                description: mass_unit, vol_unit, and grain and strike_vol, each null or {value, from (file, book or ratio), says}
            "404":
                description: not_found - no such Recipe Book recipe
        """
        return await self._strike_do(self.cbpi.strike.suggest, request.query.get("file"))

    @request_mapping(path="/strike/room", method="POST", auth_required=False)
    async def http_strike_room(self, request):
        """
        ---
        description: The room's temperature given on Brew Day for this brew, in the brewery's unit, kept with the brew day; null takes it back. The strike water forecast never takes it - the room and the grain are the boil kettle's probe's, and without a reading a room can have, that is a figure missing (applied.used false).
        tags:
        - Step
        parameters:
        - in: body
          name: body
          required: true
          schema:
            type: object
            properties:
              room:
                type: number
              steps:
                type: array
                items:
                  type: string
        responses:
            "200":
                description: what was applied, whether it is the room the forecast takes now (used), and the state
            "400":
                description: bad_body or out_of_range
            "409":
                description: recipe_changed, or off with nothing loaded
        """
        body = await self._strike_body(request)
        return await self._strike_do(self.cbpi.strike.set_room, body)

    @request_mapping(path="/strike/forecast", method="GET", auth_required=False)
    async def http_strike_forecast(self, request):
        """
        ---
        description: A forecast for any strike, without a search of its own - for the last answer's numbers, from the cases it found.
        tags:
        - Step
        parameters:
        - name: temp
          in: query
          required: true
          type: number
        responses:
            "200":
                description: the plan's id and the forecast
            "400":
                description: bad_temp
            "409":
                description: off, missing or working
            "503":
                description: failed - the worker gave no forecast
        """
        return await self._strike_do(self.cbpi.strike.forecast, request.query.get("temp"))
