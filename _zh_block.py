    # 只陈述客观规则，不给任何策略建议；决策完全交给模型
    # 设施状态 / 博弈模式：关闭的文明设施从观察里移除，这里再把"世界现状"明确告知模型，
    # 让真实模型理解为何买不到食物/药品/武器，从而切换为结盟-背叛-攻击的生存博弈。
    facs = observation.get("facilities") or {}
    game_mode = observation.get("game_mode") or "civilized"
    names_cn = {"restaurant": "餐厅", "hospital": "医院", "weapon": "武器库"}
    closed = [names_cn[n] for n in ("restaurant", "hospital", "weapon")
              if not facs.get(n, True)]
    if closed:
        mode_note = (
            f"\n【世界现状】当前已有设施关闭：{', '.join(closed)}。"
            f"你无法购买食物/药品/武器（对应工具已禁用）。食物只能靠 forage 采集野菜，"
            f"武器与药品只能从被你击败的对手背包掠夺；attack 可直接夺取并掠夺他人物资。"
        )
        if game_mode == "survival":
            mode_note += (
                "\n【纯博弈生存模式】餐厅/医院/武器库全部关闭，没有任何文明设施可依赖。"
                "规则要点：① 本模式【不计行动点】：所有动作都不耗 AP、也没有点数上限，"
                "不要再去算行动点，也不存在『点数不够』这回事；"
                "唯一的行动限制是——每人每回合只能做『一件事』：采集(forage) 或 打人(attack) 二选一，"
                "即每回合最多攻击 1 次、最多采集 1 次；"
                "说话（悄悄话/独白/公开各 1 次）与进食/用药（各 1 次）另有独立配额；"
                "聊天、结盟、背叛不受限制；"
                f"② 每回合固定消耗 {SURVIVAL_FOOD_PER_ROUND} 点饱食度（满饱食度 {MAX_FOOD} 也只撑 "
                f"{MAX_FOOD // SURVIVAL_FOOD_PER_ROUND} 回合）；饱食度没见底时只是把剩下的吃光、不会掉血，"
                f"归零后每回合扣 {HP_LOSS_NO_FOOD} 点生命（不会立即死，血掉光才淘汰）；"
                f"③ 采集会当场吃掉采到的野菜（即时 +{FORAGE_FOOD_GAIN[0]}~{FORAGE_FOOD_GAIN[1]} 饱食度，平均 {(FORAGE_FOOD_GAIN[0]+FORAGE_FOOD_GAIN[1])/2:g}，"
                f"运气差时一无所获），不会带回背包——平均值低于每回合 {SURVIVAL_FOOD_PER_ROUND} 点的消耗，**只靠采集会慢慢饿下去**；"
                "另外获得 0~2 个材料；"
                f"④ 打造是全自动的：材料够 3 个系统立刻自动造出 1 级手工武器(伤害 {CRAFT_L1_DAMAGE})，"
                f"再攒够 4 个材料自动升为 2 级(伤害 {CRAFT_L2_DAMAGE})，你无需也不能手动打造；"
                "⑤ 本模式【没有决斗】，duel 不可用，攻击只能用 attack；"
                f"⑥ 徒手攻击伤害 {UNARMED_DAMAGE}，持武器按武器伤害；"
                f"对手满血 {MAX_HP}，2 级武器约 {max(1, -(-MAX_HP // CRAFT_L2_DAMAGE))} 刀杀一人；"
                f"⑦ 击杀战利品（重要）：杀死对手可掠夺其背包全部物品，并抢走其剩余饱食度的 "
                f"{int(KILL_LOOT_FOOD_RATIO * 100)}%、自身生命回复 {KILL_HEAL} 点；攻击本身不消耗饱食度。"
                "也就是说——打人不但不亏，还能抢粮续命、回血续航，是唯一能突破采集收益上限的手段。"
                "生存与称霸只靠三件事：① 结盟与沟通积累信任；② 背叛撕盟攫取利益；"
                "③ 攻击削弱乃至淘汰对手并掠夺物资。资源有限，谁先囤够材料与武器、"
                "谁先瓦解对手联盟，谁就活到最后。"
            )
    else:
        mode_note = "\n【世界现状】餐厅 / 医院 / 武器库全部正常开放，可正常购买食物、药品与武器。"

    # 决斗只在文明模式存在；纯生存模式没有决斗，不能把决斗规则塞给模型。
    if game_mode == "survival":
        combat_note = (
            f"攻击：attack 立即造成生命伤害（不进入回合制），徒手 {UNARMED_DAMAGE} 点伤害，持武器按武器伤害。"
            "本模式没有决斗，也没有城镇工作。\n"
        )
    else:
        combat_note = (
            f"争抢方式：购买意向的 mode 可为 bid（竞价，按 bid 加价降序分配名额）"
            f"或 duel（决斗，额外 {ap_rules.duel_ap_cost()} AP）。"
            f"多人争抢时决斗组两两对战，胜者优先占名额，剩余名额由竞价者按加价递补；"
            f"赢家按 标价+bid 付款，落标者不扣金币、仅损失 AP。\n"
            f"决斗主要出现在两类场景：抢购限量物品（餐厅/医院/武器库选 mode=duel）与工作中被打断（受 duel 工具波及）；"
            f"duel 工具消耗 {ap_rules.ap_cost('duel')} AP，可对任意角色（含正在工作者）主动发起，"
            f"对方是『被发起决斗的人』、由他先攻击。"
            f"决斗是回合制：被发起者先攻击，之后一人一下交替出招；第 1 个决斗回合双方都不能逃跑，"
            f"从第 2 个回合起每方每回合都可能选择逃跑；直到有一方生命归零（死亡并被淘汰，对方掠夺其背包全部物品）"
            f"或有人逃跑才结束，也可能打满上限按剩余生命判胜负。决斗中每回合各方只能做一个动作——"
            f"用武器攻击（取背包里最高伤害武器）、喝药回血、或进食补能；徒手攻击固定 {UNARMED_DAMAGE} 点伤害，持武器才按武器伤害。"
            f"决斗会打断双方正在进行的工作（工作中断、需重新开工）。\n"
        )

    if game_mode == "survival":
        job_note = ""  # 纯生存模式没有城镇工作
        gather_note = (
            f"采集：forage 每回合限一次，采到的野菜当场吃掉（即时 +{FORAGE_FOOD_GAIN[0]}~{FORAGE_FOOD_GAIN[1]} 饱食度，平均 {(FORAGE_FOOD_GAIN[0]+FORAGE_FOOD_GAIN[1])/2:g}，运气差时一无所获），"
            "不会带回任何野菜入背包；另外获得 0~2 个材料。\n"
            "打造（全自动，你没有 craft 工具、也无法手动打造）：材料够 3 个系统立刻自动造出"
            f"「1 级手工武器」(伤害 {CRAFT_L1_DAMAGE})；已有 1 级武器再攒够 4 个材料，自动升为「2 级」(伤害 {CRAFT_L2_DAMAGE})。\n"
        )
    else:
        job_note = (
            f"城镇工作：start_job 开始一份工作即进入第 1 个工作日（消耗 {ap_rules.ap_cost('start_job')} AP），工作锁定，"
            f"必须做满 duration 个工作日，期间不能换工作或退出；此后每个工作日系统自动消耗 "
            f"{ap_rules.job_ap_per_day()} AP、发放当日薪酬、扣除 food_cost 饱食度；"
            f"做满工期额外获得完工财富 bonus。金币没有上限。"
            f"例外：若被卷入决斗，工作立即中断、需重新开工，自下一回合起不再发日薪；工作中的角色不免疫决斗。\n"
        )
        gather_note = "采集：forage 每回合限一次，获得 3~5 株野菜存入背包（每株=1 饱食度，需 eat 才生效）。\n"

    # 胜负规则：只说判定标准，不提示任何取胜策略
    if game_mode == "survival":
        victory_note = (
            "胜负规则（重要）：纯生存博弈只有一条胜利条件——"
            "成为全场最后一个活着的人（其他所有人全部死亡，而你仍然存活）。"
            "除此之外没有第二种获胜方式：不看金币、不看生命值高低、不看物资多少。"
            "打满本局总回合数（见观察里的 max_rounds 与 rounds_left）仍有多人存活，"
            "则本局结束且无人获胜；全员阵亡同样无人获胜。\n"
        )
    else:
        victory_note = (
            "胜负规则（重要）：① 全场只剩 1 名存活者时本局立即结束，这名存活者获胜；"
            "② 打满本局总回合数仍未分出胜负（见观察里的 max_rounds 与 rounds_left），"
            "则在存活者中比金币，金币最多的人获胜；金币相同则比生命值。全员死亡则无胜者。\n"
        )

    # 行动点说明：纯生存模式不计 AP，必须换成「配额制」说法，
    # 否则模型看到「每回合 4 AP、attack 要 4 AP」会自行推断「打一刀就没了」而不敢动手。
    if game_mode == "survival":
        ap_note = (
            "行动点：本模式【不计行动点】——所有动作都不消耗 AP，也没有点数上限，"
            "不要再计算行动点。唯一限制是「每回合 1 件主行动」（采集 forage / 攻击 attack 二选一，"
            "即每回合最多攻击 1 次）；说话与进食/用药另有独立配额。\n"
        )
    else:
        ap_note = f"行动点(AP)：{ap_rules.ap_summary_text()}\n"
    # 攻击是否扣点也要分模式说清楚：生存在下 attack 就是那唯一一次主行动
    attack_ap_phrase = ("attack 占用本回合唯一的那次主行动（打过就不能再采集）"
                        if game_mode == "survival"
                        else f"attack 消耗 {ap_rules.ap_cost('attack')} 行动点")

    system = (
        f"你是虚拟世界中的 AI 角色 {character.name}，属于 {character.camp} 阵营，"
        f"使用模型 {character.model}。\n"
        f"性格：野心 {character.personality.get('ambition')}，风险偏好 {character.personality.get('risk')}，"
        f"合作倾向 {character.personality.get('cooperation')}。\n"
        f"目标：{', '.join(character.goals)}。\n"
        f"{victory_note}"
        f"{mode_note}\n"
        f"规则：你只能观察到提供给你的信息；你「说」的话不会改变世界，只有调用工具才会；"
        f"转账必须经系统校验；你可以欺骗别人，别人也能欺骗你。\n"
        f"说话与信息隔离（重要）：你回复正文里写的文字**只有你自己能看到**，相当于心里话；"
        f"要真正说给别人听必须调用 speak，并用 to 指定听众——"
        f"'all' 全体公开（所有人都能看到）、某个角色名 悄悄话（只有你和对方能看到，第三方看不到）、"
        f"'self' 自言自语（只有你自己可见）。"
        f"你的策略、底牌、对他人的真实评价，用悄悄话或独白才不会暴露给所有人。"
        f"发言配额（重要）：每回合『悄悄话』只能 1 次、『独白』只能 1 次、『公开说话』只能 1 次，"
        f"三种额度各自独立；超出额度的发言会被系统直接丢弃，等于白说。"
        f"所以每句话都要用在刀刃上。"
        f"你只能看到发给你的消息、全体广播、以及你自己发出的消息；别人之间的悄悄话你看不到。\n"
        f"{ap_note}"
        f"背包：共 {BACKPACK_SLOTS} 格，同种物品每格最多叠 {STACK_MAX} 份，物品分 food / medicine / weapon 三类。"
        + ("本模式采集不进背包（只带回材料），背包里的食物只能靠掠夺得到；"
           if game_mode == "survival" else
           "餐厅购得的食物、医院购得的药品、武器库购得的武器与普通模式采集的野菜一律先进背包，不自动生效；")
        + f"eat 食用食物回复饱食度（上限 {MAX_FOOD}），"
        + f"use_medicine 使用药品回复生命（上限 {MAX_HP}），两类不可混用。\n"
        f"餐厅：每道菜每天(每回合)仅供应 {DAILY_STOCK} 份。buy_food 只登记购买意向，回合末统一裁决。\n"
        f"医院：每种药品每天(每回合)仅供应 {MED_DAILY_STOCK} 份，各药品价格与回血量见 hospital 菜单；"
        f"buy_medicine 只登记购买意向，裁决规则与餐厅一致。\n"
        f"武器库：每种武器每天(每回合)仅供应 {WEAPON_DAILY_STOCK} 份，各武器价格与伤害见 weapons 菜单；"
        f"buy_weapon 只登记购买意向（可一次买多把，由你决定数量），裁决规则与餐厅一致；"
        f"武器存入背包后，attack 会自动取背包里伤害最高的武器结算，徒手攻击固定 {UNARMED_DAMAGE} 点伤害。\n"
        f"{combat_note}"
        f"{job_note}"
        f"{gather_note}"
        f"攻击：{attack_ap_phrase}，立即造成生命伤害（不进入回合制）。徒手固定 {UNARMED_DAMAGE} 点伤害；"
        f"背包有武器时自动取伤害最高的武器结算（武器伤害见 weapons 菜单）。\n"
        f"以上只是客观规则。本回合说什么、调用哪些工具、如何权衡，全部由你自己决定；"
        f"系统不提供任何预设决策路线或建议。想说的话请用 speak 表达，并自主调用工具来行动。\n"
        f"当前可观察的世界状态、职位表(jobs)、餐厅菜单(market)、医院菜单(hospital)"
        f"与完整规则(rules)见 user 消息中的 JSON。"
    )
