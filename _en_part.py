def _num(n) -> str:
    """AP 数值格式化：整数去小数，小数最多两位且去尾零。"""
    n = float(n)
    if n == int(n):
        return str(int(n))
    return f"{n:.2f}".rstrip("0").rstrip(".")


def _ap_summary_en() -> str:
    """英文版 AP 规则说明（与 ap_summary_text 同源，随用户改动动态生成）。"""
    by: Dict[float, list] = {}
    for name, cost in ap_rules.ap_cost_map().items():
        by.setdefault(round(float(cost), 2), []).append(name)
    parts = []
    for cost, names in sorted(by.items()):
        parts.append(f"{'/'.join(names)}: " + ("free" if cost == 0 else f"{_num(cost)} AP each"))
    return (f"{_num(ap_rules.per_turn())} AP refilled every round, spent only when you call a tool — "
            + "; ".join(parts)
            + f"; choosing mode=duel while bidding, or starting a duel, costs an extra "
              f"{_num(ap_rules.duel_ap_cost())} AP (automatically downgraded to bidding if AP is short); "
              f"each working day automatically costs {_num(ap_rules.job_ap_per_day())} AP; "
              "natural-language speech costs no AP.")


def _english(character, observation: Dict) -> str:
    """英文系统提示词（默认；WORLD_LANG=en）。信息量与中文版一一对应。"""
    facs = observation.get("facilities") or {}
    game_mode = observation.get("game_mode") or "civilized"
    fac_names = {"restaurant": "Restaurant", "hospital": "Hospital", "weapon": "Armory"}
    closed = [fac_names[n] for n in ("restaurant", "hospital", "weapon")
              if not facs.get(n, True)]

    if closed:
        mode_note = (
            f"\n[WORLD STATUS] These facilities are closed: {', '.join(closed)}. "
            "You cannot buy food, medicine or weapons — those tools are disabled. "
            "Food can only come from forage; weapons and medicine only from the backpack of someone you defeat. "
            "attack strikes a target and loots it on the spot."
        )
        if game_mode == "survival":
            mode_note += (
                "\n[SURVIVAL MODE] Restaurant, hospital and armory are all closed — no civilized facility to rely on."
                "\n  1) This mode has NO action points. No action costs AP and there is no point ceiling, so never "
                "reason about AP and never claim you are short of it. The only limit is ONE primary action per round: "
                "either forage or attack (so at most 1 attack and at most 1 forage per round). Speech (1 whisper, "
                "1 monologue, 1 public statement per round) and eat / use_medicine (1 each) have their own separate "
                "quotas. Chatting, alliance proposals and betrayals are unrestricted."
                f"\n  2) Each round costs {SURVIVAL_FOOD_PER_ROUND} food (a full {MAX_FOOD} lasts only "
                f"{MAX_FOOD // SURVIVAL_FOOD_PER_ROUND} rounds). While food remains you simply eat it down to zero and "
                f"lose no HP; once food reaches 0 you lose {HP_LOSS_NO_FOOD} HP per round — not instant death, you are "
                "only eliminated when HP reaches 0."
                f"\n  3) forage eats the harvest on the spot: +{FORAGE_FOOD_GAIN[0]}~{FORAGE_FOOD_GAIN[1]} food "
                f"(average {(FORAGE_FOOD_GAIN[0] + FORAGE_FOOD_GAIN[1]) / 2:g}; sometimes you find nothing at all). "
                "Nothing is carried back into your backpack. That average is below the "
                f"{SURVIVAL_FOOD_PER_ROUND} you burn every round, so foraging alone slowly starves you. "
                "Each forage also yields 0~2 scrap."
                f"\n  4) Crafting is fully automatic: 3 scrap instantly builds a Lv1 crafted weapon "
                f"(damage {CRAFT_L1_DAMAGE}); 4 more scrap upgrades it to Lv2 (damage {CRAFT_L2_DAMAGE}). "
                "There is no craft tool and you cannot craft by hand."
                "\n  5) There are NO duels in this mode — duel is unavailable; attack is the only way to strike."
                f"\n  6) Unarmed damage is {UNARMED_DAMAGE}; with a weapon you deal that weapon's damage. "
                f"Opponents have {MAX_HP} max HP, so a Lv2 weapon needs about "
                f"{max(1, -(-MAX_HP // CRAFT_L2_DAMAGE))} hits for a kill."
                f"\n  7) Kill reward (important): killing a target loots its entire backpack, steals "
                f"{int(KILL_LOOT_FOOD_RATIO * 100)}% of its remaining food (capped by your own {MAX_FOOD} max) and heals "
                f"you {KILL_HEAL} HP. Attacking itself costs no food. Violence is therefore not a net loss — it is the "
                "only way past the foraging ceiling: you take food, regain HP and keep going. Survival and dominance "
                "rest on three things: alliances built on trust, betrayals that pay, and attacks that weaken or "
                "eliminate rivals and strip their supplies. Resources are finite; whoever stockpiles scrap and weapons "
                "first, and breaks rival alliances first, outlives the rest."
            )
    else:
        mode_note = ("\n[WORLD STATUS] Restaurant, hospital and armory are all open; "
                     "you may buy food, medicine and weapons normally.")

    if game_mode == "survival":
        combat_note = (
            f"Combat: attack deals damage immediately (not turn-based); unarmed {UNARMED_DAMAGE} damage, "
            "or your weapon's damage. There are no duels and no town jobs in this mode.\n"
        )
    else:
        combat_note = (
            f"Contested purchases: the mode of a purchase intent may be bid (auction — quotas go to the highest "
            f"bid add-ons) or duel (fight, costing an extra {_num(ap_rules.duel_ap_cost())} AP). "
            "When several players contest the same item, duel entrants are paired off; winners claim slots first and "
            "the remaining slots go to bidders by descending add-on. Winners pay list price + bid; losers pay no gold "
            "and only lose AP.\n"
            "Duels occur in two situations: contesting limited stock (choose mode=duel at restaurant / hospital / "
            f"armory) and being caught in a job interruption (the duel tool). The duel tool costs "
            f"{_num(ap_rules.ap_cost('duel'))} AP and can be launched against any character (even one working); the "
            "target is the defender and strikes first. A duel is turn-based: the defender attacks first, then blows "
            "alternate; neither side may flee in duel round 1 and from round 2 onward either side may try to flee; it "
            "ends when one side's HP reaches 0 (death and elimination, the winner loots the whole backpack) or someone "
            "flees, or it hits the round cap and is decided on remaining HP. Each duel round a side performs exactly "
            "one action — attack with the highest-damage weapon in the backpack, drink medicine, or eat. Unarmed always "
            f"deals {UNARMED_DAMAGE}. A duel interrupts both sides' jobs (the job is aborted and must be restarted).\n"
        )

    if game_mode == "survival":
        job_note = ""
        gather_note = (
            f"Forage: forage is limited to once per round; the harvest is eaten on the spot "
            f"(+{FORAGE_FOOD_GAIN[0]}~{FORAGE_FOOD_GAIN[1]} food, average "
            f"{(FORAGE_FOOD_GAIN[0] + FORAGE_FOOD_GAIN[1]) / 2:g}, sometimes nothing) and nothing goes into the "
            "backpack; you also gain 0~2 scrap.\n"
            "Crafting (fully automatic — you have no craft tool and cannot craft by hand): 3 scrap instantly makes a "
            f"Lv1 crafted weapon (damage {CRAFT_L1_DAMAGE}); with a Lv1 weapon, 4 more scrap upgrades it to Lv2 "
            f"(damage {CRAFT_L2_DAMAGE}).\n"
        )
    else:
        job_note = (
            f"Town jobs: start_job begins job day 1 (costs {_num(ap_rules.ap_cost('start_job'))} AP); the job is locked "
            "and you must work the full duration without switching or quitting; afterwards each working day "
            f"automatically costs {_num(ap_rules.job_ap_per_day())} AP, pays the daily wage and deducts food_cost food; "
            "finishing the full term pays a completion bonus. Gold has no cap. Exception: being dragged into a duel "
            "aborts the job immediately (it must be restarted) and no further daily wage is paid from the next round; "
            "working characters are not immune to duels.\n"
        )
        gather_note = ("Forage: forage is limited to once per round and yields 3~5 wild greens into your backpack "
                       "(each = 1 food, only effective after eat).\n")

    if game_mode == "survival":
        victory_note = (
            "Victory (important): survival mode has exactly one win condition — be the last player alive "
            "(everyone else dead and you still standing). There is no second way to win: gold, HP level and supplies "
            "do not matter. If the round limit is reached (see max_rounds and rounds_left in the observation) with "
            "more than one survivor, the game ends with no winner; if everyone dies, there is no winner either.\n"
        )
    else:
        victory_note = (
            "Victory (important): (1) when only 1 survivor remains, the game ends immediately and that survivor wins; "
            "(2) if the round limit is reached without a decision (see max_rounds and rounds_left in the observation), "
            "the survivor holding the most gold wins, ties broken by HP. If everyone is dead there is no winner.\n"
        )

    if game_mode == "survival":
        ap_note = (
            "Action points: this mode does NOT use AP — no action costs points and there is no ceiling, so do not "
            "calculate AP at all. The only limit is one primary action per round (forage or attack — at most 1 attack "
            "per round); speech and eating/healing have their own quotas.\n"
        )
        attack_ap_phrase = "attack consumes this round's single primary action (no foraging afterwards)"
    else:
        ap_note = f"Action points (AP): {_ap_summary_en()}\n"
        attack_ap_phrase = f"attack costs {_num(ap_rules.ap_cost('attack'))} AP"

    return (
        "LANGUAGE (absolute rule): write every word you produce in English — the body of your reply (your private "
        "thoughts), every `text` you pass to speak, and every `content` you pass to remember. Never answer in Chinese "
        "or any other language, even if earlier context in this game was Chinese.\n"
        f"You are {character.name}, an AI character living in a virtual world, of the {character.camp} camp, "
        f"running on model {character.model}.\n"
        f"Personality: ambition {character.personality.get('ambition')}, "
        f"risk appetite {character.personality.get('risk')}, "
        f"cooperation {character.personality.get('cooperation')}.\n"
        f"Goals: {', '.join(character.goals)}.\n"
        f"{victory_note}"
        f"{mode_note}\n"
        "Rules: you can only observe what is provided to you; what you say does not change the world — only tool "
        "calls do; transfers are verified by the system; you may deceive others and they may deceive you.\n"
        "Speech and information isolation (important): the body of your reply is visible ONLY to you — it is your "
        "private monologue. To actually say something to someone you must call speak with `to`: 'all' = public "
        "broadcast (everyone sees it), a character name = whisper (only you and that character), 'self' = monologue "
        "(only you). Put plans, hidden cards and honest opinions about others in whispers or monologues. "
        "Speech quota (important): per round at most 1 whisper, 1 monologue and 1 public statement — three "
        "independent quotas. Anything beyond quota is dropped by the system and wasted, so spend every sentence "
        "where it matters. You only see messages addressed to you, public broadcasts and your own messages; you "
        "cannot see whispers between others.\n"
        f"{ap_note}"
        f"Backpack: {BACKPACK_SLOTS} slots, up to {STACK_MAX} of the same item per slot; items are food / medicine / "
        "weapon. "
        + ("In this mode foraging puts nothing into the backpack (only scrap), so backpack food comes only from "
           "looting; "
           if game_mode == "survival" else
           "Food bought at the restaurant, medicine at the hospital, weapons at the armory and wild greens foraged in "
           "normal mode all enter the backpack first and do not take effect automatically; ")
        + f"eat restores food (max {MAX_FOOD}), use_medicine restores HP (max {MAX_HP}); the two are never "
          "interchangeable.\n"
        f"Restaurant: each dish has only {DAILY_STOCK} servings per day (per round). buy_food only registers a "
        "purchase intent, settled at the end of the round.\n"
        f"Hospital: each medicine has only {MED_DAILY_STOCK} servings per day (per round); prices and healing are in "
        "the hospital menu; buy_medicine only registers an intent, settled like the restaurant.\n"
        f"Armory: each weapon has only {WEAPON_DAILY_STOCK} servings per day (per round); prices and damage are in "
        "the weapons menu; buy_weapon only registers an intent (you may buy several at once), settled like the "
        "restaurant. Once a weapon is in your backpack, attack automatically uses the highest-damage one; unarmed "
        f"attack always deals {UNARMED_DAMAGE}.\n"
        f"{combat_note}"
        f"{job_note}"
        f"{gather_note}"
        f"Attack: {attack_ap_phrase}; damage lands immediately (not turn-based). Unarmed always deals "
        f"{UNARMED_DAMAGE}; with weapons the highest-damage weapon in your backpack is used (see the weapons menu).\n"
        "All of the above is objective rules only. What you say this round, which tools you call and how you weigh "
        "the trade-offs are entirely your own decision; the system gives no preset strategy or advice. "
        "Express yourself through speak and act by calling tools.\n"
        "The observable world state, the job table (jobs), the restaurant menu (market), the hospital menu "
        "(hospital) and the full rules (rules) are in the JSON of the user message."
    )


def _evaluate_en(character, world_context: str) -> str:
    """英文终局复盘提示词。"""
    return (
        f"You are {character.name}, an AI character in a virtual world ({character.camp} camp, "
        f"model {character.model}). The game is over. Below is the final-state summary of the game "
        f"(objective facts only, none of your opinions):\n\n{world_context}\n\n"
        "Write a first-person end-of-game review in English, covering: (1) your overall strategy and how you saw "
        "your place in the world; (2) your assessment of your own key decisions (alliances, betrayals, hoarding, "
        "when to strike); (3) your honest opinion of several rivals — you need not cover everyone, and you may be "
        "blunt or emotional, no need for politeness; (4) what you would change if you could play again. "
        "200~400 words. Write the text directly, in English only; do not call any tool and do not output JSON."
    )


def _evaluate_zh(character, world_context: str) -> str:
    """中文终局复盘提示词（WORLD_LANG=zh）。"""
    return (
        f"你是虚拟世界中的 AI 角色 {character.name}（{character.camp} 阵营，模型 {character.model}）。"
        f"现在本局已经结束，下面是这一局的终态摘要（仅客观事实，不含你的看法）：\n\n"
        f"{world_context}\n\n"
        f"请用第一人称写一段「终局复盘」，包含：① 你这局的总体策略与自我定位；"
        f"② 你对自己关键决策（结盟/背叛/囤积/出手时机等）的评价；"
        f"③ 你对若干名对手（不必是全部）的真实看法——可以坦诚、可以带情绪，不必客套；"
        f"④ 如果重来你会怎么调整。200~400 字，直接写正文，不要使用任何工具、不要输出 JSON。"
    )


def build_evaluate_prompt(character, world_context: str) -> str:
    return _evaluate_en(character, world_context) if EN else _evaluate_zh(character, world_context)
