local OUTPUT_PATH = "telemetry_state.json"
local POLL_INTERVAL = 0.2
local SLOW_INTERVAL = 1.0
local HEARTBEAT_INTERVAL = 2.0

local last_poll = 0
local last_slow_poll = -SLOW_INTERVAL
local last_flush_clock = 0
local last_written_payload = nil
local logged_inventory_diagnostic = false

local enum_maps_cache = {}
local item_name_cache = {}
local cached_equip_types = nil
local cached_weapon_type = nil
local cached_msg_get_method = nil
local searched_msg_get_method = false
local cached_scene_manager = nil
local cached_scene_manager_tdef = nil
local cached_scene_view_tdef = nil

local cached_world_items = nil
local cached_collectibles = nil
local cached_files_summary = nil
local vec3_member_cache = {}

local CP10_CHAPTER_MAP = {
    cp10_chp0_1 = 0, cp10_chp1_0 = 1,
    cp10_chp1_1 = 1, cp10_chp1_2 = 2, cp10_chp1_3 = 3,
    cp10_chp2_1 = 4, cp10_chp2_2 = 5, cp10_chp2_3 = 6,
    cp10_chp3_1 = 7, cp10_chp3_2 = 8, cp10_chp3_3 = 9,
    cp10_chp4_1 = 10, cp10_chp4_2 = 11, cp10_chp4_3 = 12,
    cp10_chp5_1 = 13, cp10_chp5_2 = 14, cp10_chp5_3 = 15, cp10_chp5_4 = 16,
}

local CP11_CHAPTER_MAP = {
    cp11_chp0_1 = 0,
    cp11_chp1_1 = 1, cp11_chp1_2 = 2,
    cp11_chp2_1 = 3, cp11_chp2_2 = 4,
    cp11_chp3_1 = 5, cp11_chp3_2 = 6,
    cp11_chp4_1 = 7, cp11_chp4_2 = 8,
    cp11_chp5_1 = 9,
}

local DIFFICULTY_LABELS = {
    Rank_10 = "辅助",
    Rank_20 = "标准",
    Rank_30 = "硬核",
    Rank_40 = "专家",
}

local function managed_call(object, name, ...)
    if object == nil then
        return nil
    end
    local ok, value = pcall(object.call, object, name, ...)
    if ok then
        return value
    end
    return nil
end

local function managed_field(object, name)
    if object == nil then
        return nil
    end
    local ok, value = pcall(object.get_field, object, name)
    if ok then
        return value
    end
    return nil
end

local function has_keyword(name, keywords)
    local lower = name:lower()
    for _, keyword in ipairs(keywords) do
        if lower:find(keyword, 1, true) then
            return true
        end
    end
    return false
end

local function safe_field(object, name)
    local ok, value = pcall(function()
        return object[name]
    end)
    if ok and type(value) == "number" then
        return value
    end
    return nil
end

local function safe_array_item(arr, index)
    if arr == nil then
        return nil
    end
    local ok, value = pcall(function()
        return arr[index]
    end)
    if ok and value ~= nil then
        return value
    end
    return managed_call(arr, "GetValue", index)
end

local function scalar(value)
    local value_type = type(value)
    if value_type == "number" or value_type == "boolean" or value_type == "string" then
        return value
    end
    return nil
end

local function round_num(value, decimals)
    if type(value) ~= "number" then
        return nil
    end
    local factor = 10 ^ (decimals or 2)
    return math.floor(value * factor + 0.5) / factor
end

local function vec3_to_table(vec)
    if vec == nil then
        return nil
    end
    local x = safe_field(vec, "x")
    local y = safe_field(vec, "y")
    local z = safe_field(vec, "z")
    if x == nil or y == nil or z == nil then
        return nil
    end
    return {x = x, y = y, z = z}
end

local function get_enum_map(type_name)
    if enum_maps_cache[type_name] ~= nil then
        return enum_maps_cache[type_name]
    end
    local definition = sdk.find_type_definition(type_name)
    if definition == nil then
        return nil
    end
    local names = {}
    local ok_f, fields = pcall(definition.get_fields, definition)
    if ok_f and fields ~= nil then
        for _, field in ipairs(fields) do
            local ok, value = pcall(function() return field:get_data(nil) end)
            if ok and type(value) == "number" then
                names[tostring(value)] = field:get_name()
            end
        end
    end
    enum_maps_cache[type_name] = names
    return names
end

local function enum_lookup(type_name, value)
    if type(value) ~= "number" then
        return nil
    end
    local map = get_enum_map(type_name)
    if map ~= nil then
        return map[tostring(value)]
    end
    return nil
end

local function get_message_get_method()
    if searched_msg_get_method then
        return cached_msg_get_method
    end
    searched_msg_get_method = true
    local msg_tdef = sdk.find_type_definition("via.gui.message")
    if msg_tdef == nil then
        return nil
    end
    local ok_m, methods = pcall(msg_tdef.get_methods, msg_tdef)
    if not ok_m or methods == nil then
        return nil
    end
    for _, method in ipairs(methods) do
        if method:get_name() == "get" and method:get_num_params() == 1 then
            local ok_p, ptypes = pcall(method.get_param_types, method)
            if ok_p and ptypes ~= nil and ptypes[1] ~= nil then
                local ok_fn, pfname = pcall(ptypes[1].get_full_name, ptypes[1])
                if ok_fn and pfname == "System.Guid" then
                    cached_msg_get_method = method
                    return method
                end
            end
        end
    end
    return nil
end

local function resolve_message_guid(guid)
    if guid == nil then
        return nil
    end
    local method = get_message_get_method()
    if method == nil then
        return nil
    end
    local ok, text = pcall(function()
        return method:call(nil, guid)
    end)
    if ok and type(text) == "string" and text ~= "" then
        return text
    end
    return nil
end

local function resolve_item_name(item_id)
    if type(item_id) ~= "number" or item_id <= 0 then
        return nil
    end
    if item_name_cache[item_id] ~= nil then
        return item_name_cache[item_id]
    end
    local ok_im, im = pcall(sdk.get_managed_singleton, sdk.game_namespace("ItemManager"))
    if not ok_im or im == nil then
        return nil
    end
    local msg_mgr = managed_call(im, "get_ItemMessageManager")
    if msg_mgr == nil then
        return nil
    end
    local guid = managed_call(msg_mgr, "getItemNameMsgId", item_id)
    local name = resolve_message_guid(guid)
    if name ~= nil then
        item_name_cache[item_id] = name
    end
    return name
end

local HEALTH_GETTERS = {
    "get_CurrentHitPoint", "getCurrentHitPoint", "get_CurrentHealth",
    "get_CurrentHp", "get_CurrentHP", "get_CurrentValue", "get_Current", "getCurrent",
    "get_HitPoint", "get_Hp", "get_HP", "get_Value",
}
local HEALTH_FIELDS = {
    "_CurrentHitPoint", "CurrentHitPoint", "<CurrentHitPoint>k__BackingField",
    "_CurrentHealth", "_CurrentHp", "_CurrentHP", "_CurrentValue", "CurrentValue",
    "<CurrentValue>k__BackingField", "_Current", "Current", "<Current>k__BackingField",
    "_HitPoint", "_Hp", "_HP", "_Value", "Value", "<Value>k__BackingField",
}
local MAX_HEALTH_GETTERS = {
    "get_DefaultHitPoint", "get_MaxHitPoint", "get_CurrentMaxHitPoint",
    "get_MaxValue", "get_DefaultValue",
}
local MAX_HEALTH_FIELDS = {
    "_DefaultHitPoint", "DefaultHitPoint", "<DefaultHitPoint>k__BackingField",
    "_MaxHitPoint", "MaxHitPoint", "<MaxHitPoint>k__BackingField",
    "_CurrentMaxHitPoint", "CurrentMaxHitPoint", "<CurrentMaxHitPoint>k__BackingField",
    "_MaxValue", "MaxValue", "<MaxValue>k__BackingField",
}

local function read_number_by_members(object, getters, fields)
    if object == nil or type(object) == "number" then
        return nil
    end
    for _, name in ipairs(getters) do
        local value = managed_call(object, name)
        if type(value) == "number" then
            return value
        end
    end
    for _, name in ipairs(fields) do
        local value = managed_field(object, name)
        if type(value) == "number" then
            return value
        end
    end
    return nil
end

local function read_health_info(context)
    local hit_point = managed_call(context, "get_HitPoint")
        or managed_field(context, "<HitPoint>k__BackingField")
    if type(hit_point) == "number" then
        return hit_point, nil, nil, hit_point <= 0
    end
    local vital = managed_call(context, "get_HitPointVital")
        or managed_call(context, "getHitPointVital")
        or managed_field(context, "_HitPointVital")
    local current = read_number_by_members(hit_point, HEALTH_GETTERS, HEALTH_FIELDS)
        or read_number_by_members(vital, HEALTH_GETTERS, HEALTH_FIELDS)
    local max_hp = read_number_by_members(hit_point, MAX_HEALTH_GETTERS, MAX_HEALTH_FIELDS)
        or read_number_by_members(vital, MAX_HEALTH_GETTERS, MAX_HEALTH_FIELDS)
    local ratio = nil
    if type(current) == "number" and type(max_hp) == "number" and max_hp > 0 then
        ratio = current / max_hp
    end
    local is_dead = nil
    if hit_point ~= nil then
        local live_flag = managed_call(hit_point, "get_IsLive")
        if type(live_flag) == "boolean" then
            is_dead = not live_flag
        else
            local dead_flag = managed_call(hit_point, "get_IsDead")
            if type(dead_flag) == "boolean" then
                is_dead = dead_flag
            end
        end
    end
    if is_dead == nil and type(current) == "number" then
        is_dead = current <= 0
    end
    return current, max_hp, ratio, is_dead
end

local function read_heading(transform)
    local rotation = managed_call(transform, "get_Rotation")
    if rotation == nil then
        return nil
    end

    local x = safe_field(rotation, "x")
    local y = safe_field(rotation, "y")
    local z = safe_field(rotation, "z")
    local w = safe_field(rotation, "w")
    if x ~= nil and y ~= nil and z ~= nil and w ~= nil then
        local yaw = math.atan(2 * (w * y + x * z), 1 - 2 * (x * x + y * y))
        return math.deg(yaw)
    end
    return nil
end

local function read_context_position(context)
    if context == nil then
        return nil, nil
    end
    local body = managed_call(context, "get_BodyGameObject")
    local transform = managed_call(body, "get_Transform")
    local position = managed_call(transform, "get_Position")
    return vec3_to_table(position), transform
end

local function distance_3d(a, b)
    if a == nil or b == nil then
        return nil
    end
    if type(a.x) ~= "number" or type(a.y) ~= "number" or type(a.z) ~= "number"
        or type(b.x) ~= "number" or type(b.y) ~= "number" or type(b.z) ~= "number" then
        return nil
    end
    local dx = a.x - b.x
    local dy = a.y - b.y
    local dz = a.z - b.z
    return round_num(math.sqrt(dx * dx + dy * dy + dz * dz), 2)
end

local function json_number(value)
    if type(value) ~= "number" or value ~= value or value == math.huge or value == -math.huge then
        return "null"
    end
    if value == 0 then
        return "0"
    end
    if math.floor(value) == value and math.abs(value) < 9007199254740992 then
        return string.format("%.0f", value)
    end
    return string.format("%.6f", value)
end

local function json_string(value)
    if value == nil then
        return "null"
    end
    return '"' .. tostring(value):gsub("\\", "\\\\"):gsub('"', '\\"'):gsub("[\r\n]", " ") .. '"'
end

local function list_values(list, limit)
    local values = {}
    local count = managed_call(list, "get_Count")
    if type(count) ~= "number" then
        return values
    end
    for index = 0, math.min(count, limit or 100) - 1 do
        local value = managed_call(list, "get_Item", index)
        if value ~= nil then
            values[#values + 1] = value
        end
    end
    return values
end

local function collection_kind(collection)
    if collection == nil then return nil end
    local ok, definition = pcall(function() return collection:get_type_definition() end)
    if not ok or definition == nil then return nil end
    local type_name = definition:get_full_name()
    if type_name:find("System.Collections.Generic.List`1", 1, true) then
        return "list"
    end
    if type_name:match("%[%]$") then
        return "array"
    end
    return nil
end

local function collection_count(collection)
    local kind = collection_kind(collection)
    if kind == nil then return nil end
    local count = managed_call(collection, "get_Count")
    if kind == "list" and type(count) == "number" then return count end
    local length = kind == "array"
        and (managed_call(collection, "get_Length") or managed_field(collection, "Length"))
        or nil
    if type(length) == "number" then return length end
    return nil
end

local snapshot_managed_value

local function snapshot_managed_object(object, keywords, depth)
    if object == nil or depth > 2 then
        return nil
    end
    local ok, definition = pcall(function() return object:get_type_definition() end)
    if not ok or definition == nil then
        local object_type = type(object)
        if object_type == "number" or object_type == "boolean" or object_type == "string" then
            return object
        end
        return nil
    end

    local result, seen = {}, {}
    local current = definition
    while current ~= nil and current:get_full_name() ~= "System.Object" do
        for _, field in ipairs(current:get_fields()) do
            local name = field:get_name()
            if not seen[name] and has_keyword(name, keywords) then
                seen[name] = true
                local nested = snapshot_managed_value(managed_field(object, name), keywords, depth + 1)
                if nested ~= nil then result[name] = nested end
            end
        end
        for _, method in ipairs(current:get_methods()) do
            local name = method:get_name()
            if not seen[name] and name:match("^get") and method:get_num_params() == 0
                and has_keyword(name, keywords) then
                seen[name] = true
                local nested = snapshot_managed_value(managed_call(object, name), keywords, depth + 1)
                if nested ~= nil then result[name] = nested end
            end
        end
        current = current:get_parent_type()
    end
    return next(result) ~= nil and result or nil
end

snapshot_managed_value = function(value, keywords, depth)
    if value == nil or depth > 2 then return nil end
    local value_type = type(value)
    if value_type == "number" or value_type == "boolean" or value_type == "string" then
        return value
    end
    local kind = collection_kind(value)
    local count = collection_count(value)
    if type(count) == "number" then
        local records = {}
        for index = 0, math.min(count, 50) - 1 do
            local item
            if kind == "array" then
                item = safe_array_item(value, index)
            else
                item = managed_call(value, "get_Item", index)
            end
            local record = snapshot_managed_object(item, keywords, depth + 1)
            if record ~= nil then records[#records + 1] = record end
        end
        return records
    end
    return snapshot_managed_object(value, keywords, depth)
end

local function snapshot_custom_levels(levels)
    if levels == nil then return nil end
    local ok, definition = pcall(function() return levels:get_type_definition() end)
    if not ok or definition == nil then return nil end
    local keywords = {"level", "custom", "attack", "ammo", "reload", "strength", "rapid", "critical", "stability"}
    local result = {}
    while definition ~= nil and definition:get_full_name() ~= "System.Object" do
        for _, field in ipairs(definition:get_fields()) do
            local name = field:get_name()
            local value = managed_field(levels, name)
            local value_type = type(value)
            if value_type == "number" or value_type == "boolean" or value_type == "string" then
                result[name] = value
            elseif has_keyword(name, keywords) then
                local nested = snapshot_managed_value(value, keywords, 1)
                if nested ~= nil then result[name] = nested end
            end
        end
        definition = definition:get_parent_type()
    end
    return next(result) ~= nil and result or nil
end

local function read_equip_types()
    if cached_equip_types ~= nil then
        return cached_equip_types
    end
    local result = {}
    local definition = sdk.find_type_definition("chainsaw.EquipType")
    if definition == nil then
        return result
    end
    for _, field in ipairs(definition:get_fields()) do
        local ok, value = pcall(function() return field:get_data(nil) end)
        if ok and type(value) == "number" then
            result[#result + 1] = {name = field:get_name(), value = value}
        end
    end
    if #result > 0 then
        cached_equip_types = result
    end
    return result
end

local function find_inventory_controller(manager, context)
    local controller_table = managed_field(manager, "_ControllerTable")
    local table_count = managed_call(controller_table, "get_Count")
    local entries = managed_field(controller_table, "_entries")
    local entries_length = managed_field(entries, "Length")
        or managed_call(entries, "get_Length")
        or managed_call(entries, "get_Count")
    local inspected, first_entry, first_controller, first_context = 0, nil, nil, nil
    if type(entries_length) == "number" then
        for index = 0, math.min(entries_length, 128) - 1 do
            local entry = safe_array_item(entries, index)
            if entry ~= nil then
                local hash = managed_field(entry, "hashCode")
                local controller = managed_field(entry, "value")
                if first_entry == nil then
                    first_entry, first_controller = entry, controller
                    first_context = managed_call(controller, "get__CharacterContext")
                end
                if type(hash) == "number" and hash >= 0 and controller ~= nil then
                    inspected = inspected + 1
                    local character_context = managed_call(controller, "get__CharacterContext")
                    if character_context ~= nil and tostring(character_context) == tostring(context) then
                        return controller
                    end
                end
            end
        end
    end
    if not logged_inventory_diagnostic then
        logged_inventory_diagnostic = true
        log.info("[re4_telemetry] inventory controller probe manager=" .. tostring(manager)
            .. " table_count=" .. tostring(table_count) .. " entries_length=" .. tostring(entries_length)
            .. " inspected=" .. tostring(inspected) .. " first_entry=" .. tostring(first_entry)
            .. " target_context=" .. tostring(context) .. " first_context=" .. tostring(first_context)
            .. " first_controller=" .. tostring(first_controller))
    end
    return nil
end

local function inventory_snapshot(controller)
    if controller == nil then
        return nil, nil
    end
    local items, weapons = {}, {}
    if cached_weapon_type == nil then
        cached_weapon_type = sdk.find_type_definition("chainsaw.WeaponItem")
    end
    local weapon_type = cached_weapon_type
    for _, item in ipairs(list_values(managed_call(controller, "getItems"), 120)) do
        local item_id = managed_call(item, "get_ItemId")
        local item_name = resolve_item_name(item_id)
        items[#items + 1] = {
            item_id = item_id,
            name = item_name,
            count = managed_call(item, "get_CurrentItemCount"),
            durability = managed_call(item, "get_CurrentDurability"),
            broken = managed_call(item, "get_IsBroken"),
        }
        if weapon_type ~= nil and item:get_type_definition():is_a(weapon_type) then
            local ammo_id = managed_call(item, "get_CurrentAmmo")
            weapons[#weapons + 1] = {
                item_id = item_id,
                name = item_name,
                weapon_id = managed_call(item, "get_WeaponId"),
                ammo_id = ammo_id,
                ammo_name = (type(ammo_id) == "number" and ammo_id > 0) and resolve_item_name(ammo_id) or nil,
                ammo_loaded = managed_call(item, "get_CurrentAmmoCount"),
                ammo_disp = managed_call(item, "get_CurrentDispAmmoCount"),
                ammo_tactical = managed_call(item, "get_CurrentTacticalAmmoCount"),
                ammo_max = managed_call(item, "get_CurrentAmmoMax"),
                custom_levels = snapshot_custom_levels(managed_call(item, "get_CustomLevelInWeapon")),
                parts_count = managed_call(item, "getPartsCount"),
            }
        end
    end
    local item_count_by_id = {}
    for _, item in ipairs(items) do
        if item.item_id ~= nil then
            local key = tostring(item.item_id)
            item_count_by_id[key] = (item_count_by_id[key] or 0) + (type(item.count) == "number" and item.count or 0)
        end
    end
    for _, weapon in ipairs(weapons) do
        local total_ammo = weapon.ammo_id ~= nil and item_count_by_id[tostring(weapon.ammo_id)] or nil
        weapon.ammo_in_case = total_ammo
        weapon.ammo_item_count = total_ammo
    end
    return items, weapons
end

local function find_equipped_weapon(controller, weapons, context)
    local weapon_by_item = {}
    for _, weapon in ipairs(weapons or {}) do
        weapon_by_item[tostring(weapon.item_id)] = weapon
    end
    local equipped = {}
    local main_weapon, keyword_weapon, backup_weapon = nil, nil, nil
    local weapon_type_backup = managed_call(context, "get_EquipWeaponTypeBackup")
    for _, equip_type in ipairs(read_equip_types()) do
        local item_id = managed_call(controller, "getEquippedItemId", equip_type.value)
        local weapon = weapon_by_item[tostring(item_id)]
        if weapon ~= nil then
            equipped[#equipped + 1] = {
                equip_type = equip_type.name,
                item_id = item_id,
                weapon_id = weapon.weapon_id,
                name = weapon.name,
            }
            local lower_name = equip_type.name:lower()
            if main_weapon == nil and lower_name == "main" then
                main_weapon = weapon
            end
            if keyword_weapon == nil and (lower_name:find("current", 1, true)
                or lower_name:find("active", 1, true)
                or lower_name == "weapon") then
                keyword_weapon = weapon
            end
            if backup_weapon == nil and weapon_type_backup ~= nil
                and tostring(weapon_type_backup) == tostring(equip_type.value) then
                backup_weapon = weapon
            end
        end
    end
    local current = main_weapon or keyword_weapon or backup_weapon
    if current == nil and #equipped == 1 then
        current = weapon_by_item[tostring(equipped[1].item_id)]
    end
    return current, equipped
end

local function read_quest_progress()
    local ok, manager = pcall(function()
        return sdk.get_managed_singleton(sdk.game_namespace("QuestManager"))
    end)
    if not ok or manager == nil then
        return nil, "quest_manager_unavailable"
    end

    local orders = managed_call(manager, "get_Orders")
    local order_saves = managed_field(manager, "OrderSaves")
    local completed_orders = managed_call(manager, "getCompletedQuestOrder")
    local counts = {
        order_count = collection_count(orders),
        saved_order_count = collection_count(order_saves),
        completed_order_count = collection_count(completed_orders),
    }
    if counts.order_count == nil and counts.saved_order_count == nil
        and counts.completed_order_count == nil then
        return nil, "quest_order_counts_unavailable"
    end

    local order_records = {}
    local order_count = counts.order_count or 0
    for index = 0, math.min(order_count, 32) - 1 do
        local order = managed_call(orders, "get_Item", index)
        if order ~= nil then
            local record = {
                quest_id = scalar(managed_call(order, "get_QID")),
                file_id = scalar(managed_call(order, "get_FileId")),
                quest_kind = scalar(managed_call(order, "get_Kind")),
                phase = scalar(managed_call(order, "get_CurrPhase")),
                retry_count = scalar(managed_call(order, "get_RemainRetryCount")),
                visible_enemy_icon = scalar(managed_call(order, "get_IsVisibleEnemyIcon")),
                has_found_strong_enemy = scalar(managed_field(order, "HasFoundStrongEnemy")),
                complete_hint = scalar(managed_call(order, "getQuestCompleteHintString")),
                clear_hint_pos_text = scalar(managed_call(order, "getQuestClearHintPositionString")),
                subtasks = {},
            }
            record.quest_kind_name = enum_lookup("chainsaw.QuestKind", record.quest_kind)
            record.phase_name = enum_lookup("chainsaw.QuestOrder.Phase", record.phase)
            local subtasks = managed_call(order, "getSubTasks")
            local subtask_count = collection_count(subtasks) or 0
            record.subtask_count = subtask_count
            for subtask_index = 0, math.min(subtask_count, 32) - 1 do
                local subtask = managed_call(subtasks, "get_Item", subtask_index)
                if subtask ~= nil then
                    local subtask_record = {
                        quest_id = scalar(managed_call(subtask, "get_QuestId")),
                        result = scalar(managed_call(subtask, "get_CurrResult")),
                        current_item_count = scalar(managed_call(subtask, "getItemCurrentCount")),
                        max_item_count = scalar(managed_call(subtask, "getItemMaxCount")),
                        current_occurrence_count = scalar(managed_call(subtask, "getCurrentOccurrenceCount")),
                        max_occurrence_count = scalar(managed_call(subtask, "getMaxOccurrenceCount")),
                        condition_type = scalar(managed_call(subtask, "getConditionType")),
                    }
                    subtask_record.result_name = enum_lookup("chainsaw.QuestResult", subtask_record.result)
                    subtask_record.condition_type_name = enum_lookup("chainsaw.QuestConditionType", subtask_record.condition_type)
                    record.subtasks[#record.subtasks + 1] = subtask_record
                end
            end
            order_records[#order_records + 1] = record
        end
    end
    counts.orders = order_records
    return counts, nil
end

local function resolve_chapter_info(chapter_name)
    if type(chapter_name) ~= "string" then
        return nil, "other"
    end
    if CP10_CHAPTER_MAP[chapter_name] ~= nil then
        return CP10_CHAPTER_MAP[chapter_name], "main"
    end
    if CP11_CHAPTER_MAP[chapter_name] ~= nil then
        return CP11_CHAPTER_MAP[chapter_name], "separate_ways"
    end
    if chapter_name:match("^cp10_") then
        return nil, "main"
    end
    if chapter_name:match("^cp11_") then
        return nil, "separate_ways"
    end
    return nil, "other"
end

local function read_campaign_and_objective()
    local campaign = nil
    local stage_identifier = nil
    local ok_cm, cm = pcall(sdk.get_managed_singleton, sdk.game_namespace("CampaignManager"))
    if ok_cm and cm ~= nil then
        local chapter_id = scalar(managed_call(cm, "get_CurrentChapter"))
        local chapter_name = enum_lookup("chainsaw.ChapterID", chapter_id)
        local chapter_number, campaign_mode = resolve_chapter_info(chapter_name)
        local difficulty = scalar(managed_call(cm, "get_CurrentDifficulty"))
        local difficulty_name = enum_lookup("chainsaw.CampaignManager.Difficulty", difficulty)
        campaign = {
            chapter_id = chapter_id,
            chapter_name = chapter_name,
            chapter_number = chapter_number,
            campaign_mode = campaign_mode,
            difficulty = difficulty,
            difficulty_name = difficulty_name,
            difficulty_label = difficulty_name and DIFFICULTY_LABELS[difficulty_name] or nil,
            save_count = scalar(managed_call(cm, "get_SaveCount")),
            is_new_game = scalar(managed_call(cm, "get_IsNewGame")),
            campaign_key = scalar(managed_call(cm, "get_CurrentCampaignKey")),
        }
        local si = managed_call(cm, "get_CurrentStageIdentifier")
        if si ~= nil then
            stage_identifier = {
                location_id = scalar(managed_call(si, "get_Location")),
                area_id = scalar(managed_call(si, "get_Area")),
                stage_hash = scalar(managed_call(si, "get_StageHash")),
            }
        end
    end

    local objective = nil
    local ok_pm, pm = pcall(sdk.get_managed_singleton, sdk.game_namespace("PurposeManager"))
    if ok_pm and pm ~= nil then
        local purpose_id = scalar(managed_call(pm, "get_CurrPurposeID"))
        local purpose_text = nil
        if purpose_id ~= nil then
            local pguid = managed_call(pm, "getPurposeAsGuid", purpose_id)
            purpose_text = resolve_message_guid(pguid)
        end
        objective = {
            purpose_id = purpose_id,
            purpose_text = purpose_text,
        }
    end

    return campaign, objective, stage_identifier
end

local function read_map_state(stage_identifier)
    local ok_mm, mm = pcall(sdk.get_managed_singleton, sdk.game_namespace("MapManager"))
    if not ok_mm or mm == nil then
        return stage_identifier
    end
    local map_scene_id = scalar(managed_call(mm, "get_CurrMapSceneID"))
    local map_state = {
        map_scene_id = map_scene_id,
        map_scene_name = enum_lookup("chainsaw.MapDefine.MapSceneID", map_scene_id),
        floor_id = scalar(managed_call(mm, "get_CurrMapFloorID")),
        player_floor_id = scalar(managed_call(mm, "get_CurrMapPlayerFloorID")),
        partner_floor_id = scalar(managed_call(mm, "get_CurrMapPartnerFloorID")),
        treasure_map_item_id = scalar(managed_call(mm, "getCurrentSceneTreasureMapItemID")),
        is_map_moving = scalar(managed_call(mm, "get_IsMapMoving")),
    }
    if stage_identifier ~= nil then
        map_state.location_id = stage_identifier.location_id
        map_state.area_id = stage_identifier.area_id
        map_state.stage_hash = stage_identifier.stage_hash
    end
    return map_state
end

local function read_camera_state()
    if cached_scene_manager == nil then
        local ok_sm, sm = pcall(sdk.get_native_singleton, "via.SceneManager")
        if ok_sm and sm ~= nil then
            cached_scene_manager = sm
        end
    end
    if cached_scene_manager_tdef == nil then
        cached_scene_manager_tdef = sdk.find_type_definition("via.SceneManager")
    end
    if cached_scene_view_tdef == nil then
        cached_scene_view_tdef = sdk.find_type_definition("via.SceneView")
    end

    local camera = nil
    if cached_scene_manager ~= nil and cached_scene_manager_tdef ~= nil then
        local ok_mv, main_view = pcall(sdk.call_native_func, cached_scene_manager, cached_scene_manager_tdef, "get_MainView")
        if ok_mv and main_view ~= nil then
            local primary_cam = managed_call(main_view, "get_PrimaryCamera")
            if primary_cam == nil and cached_scene_view_tdef ~= nil then
                local ok_pc, pc = pcall(sdk.call_native_func, main_view, cached_scene_view_tdef, "get_PrimaryCamera")
                if ok_pc then primary_cam = pc end
            end
            if primary_cam ~= nil then
                local go = managed_call(primary_cam, "get_GameObject")
                local transform = (go ~= nil and managed_call(go, "get_Transform"))
                    or managed_call(primary_cam, "get_Transform")
                if transform ~= nil then
                    local pos = vec3_to_table(managed_call(transform, "get_Position"))
                    local yaw = read_heading(transform)
                    local pitch = nil
                    local euler = managed_call(transform, "get_EulerAngle")
                    if euler ~= nil then
                        local ex = safe_field(euler, "x")
                        if ex ~= nil then
                            pitch = round_num(math.deg(ex), 2)
                        end
                    end
                    camera = {
                        position = pos,
                        yaw_deg = round_num(yaw, 2),
                        pitch_deg = pitch,
                    }
                end
            end
        end
    end

    local ok_cs, cs = pcall(sdk.get_managed_singleton, sdk.game_namespace("CameraSystem"))
    if ok_cs and cs ~= nil then
        if camera == nil then
            camera = {}
        end
        camera.is_event_camera = scalar(managed_call(cs, "get_IsEventCamera"))
    end
    return camera
end

local function read_game_rank()
    local ok_gr, grs = pcall(sdk.get_managed_singleton, sdk.game_namespace("GameRankSystem"))
    if not ok_gr or grs == nil then
        return nil
    end
    return {
        game_rank = scalar(managed_call(grs, "get_GameRank")),
        action_point = round_num(scalar(managed_call(grs, "get_ActionPoint")), 2),
        min_rank = scalar(managed_call(grs, "getMinRank")),
        max_rank = scalar(managed_call(grs, "getMaxRank")),
        enemy_damage_rate = round_num(scalar(managed_call(grs, "getRankEnemyDamageRate")), 3),
    }
end

local function read_player_state(context)
    local kind_id = scalar(managed_call(context, "get_KindID"))
    return {
        character_kind_id = kind_id,
        character_kind_name = enum_lookup("chainsaw.CharacterKindID", kind_id),
        occurrence_key = scalar(managed_call(context, "get_OccurrenceKey")),
        in_safe_room = scalar(managed_call(context, "get_InSafeRoom")),
        is_battle = scalar(managed_call(context, "get_IsBattle")),
        is_combating = scalar(managed_call(context, "get_IsCombating")),
        is_aiming = scalar(managed_call(context, "get_IsAiming")),
        is_crouch = scalar(managed_call(context, "get_IsCrouch")),
        is_reloading = scalar(managed_call(context, "get_IsReloading")),
        is_damaging = scalar(managed_call(context, "get_IsDamaging")),
        is_weapon_changing = scalar(managed_call(context, "get_IsWeaponChanging")),
        is_event_locked = scalar(managed_call(context, "get_IsEventLocked")),
        is_wireless_call = scalar(managed_call(context, "get_IsWirelessCall")),
        operation_enable = scalar(managed_call(context, "get_OperationEnable")),
    }
end

local function read_game_state(character_manager)
    local gs = {}
    local ok_gm, gm = pcall(sdk.get_managed_singleton, sdk.game_namespace("GuiManager"))
    if ok_gm and gm ~= nil then
        gs.is_playing_event = scalar(managed_call(gm, "get_IsPlayingEvent"))
        gs.is_camera_demo = scalar(managed_call(gm, "get_IsCameraDemo"))
        gs.is_hud_off = scalar(managed_call(gm, "get_IsHudOff"))
        gs.gui_phase = scalar(managed_call(gm, "get_CurrPhase"))
        gs.pause_menu_lock = scalar(managed_call(gm, "get_hasOccupiedPauseMenuSystemLock"))
    end

    local ok_sm, sm = pcall(sdk.get_managed_singleton, sdk.game_namespace("InGameShopManager"))
    if ok_sm and sm ~= nil then
        gs.is_shop_busy = scalar(managed_call(sm, "get_IsShopFlowBusy"))
        gs.shop_phase = scalar(managed_call(sm, "get_CurrPhase"))
        gs.spinel_count = scalar(managed_call(sm, "get_CurrSpinelCount"))
    end

    if character_manager ~= nil then
        local req_go = scalar(managed_call(character_manager, "get_RequestedGameOver"))
        local res_go = scalar(managed_call(character_manager, "get_IsGameOverReserved"))
        gs.is_game_over = (req_go == true) or (res_go == true)
        local enemy_mgr = managed_call(character_manager, "get_EnemyManager")
        if enemy_mgr ~= nil then
            gs.is_combat_state = scalar(managed_call(enemy_mgr, "get_IsCombatState"))
            gs.active_enemy_count = scalar(managed_call(enemy_mgr, "get_EnemyActiveContextCount"))
        end
    end

    local ok_gmk, gmk = pcall(sdk.get_managed_singleton, sdk.game_namespace("GimmickManager"))
    if ok_gmk and gmk ~= nil then
        gs.all_blue_coin_num = scalar(managed_call(gmk, "getAllBlueCoinNum"))
        gs.all_castellan_num = scalar(managed_call(gmk, "getAllSrRamonNum"))
    end

    return gs
end

local function read_enemies_and_partner(character_manager, player_pos)
    local enemy_count = 0
    local alive_enemy_count = 0
    local nearby_enemies = {}

    local enemy_list = managed_call(character_manager, "get_EnemyContextList")
    if enemy_list ~= nil then
        local total_raw_enemies = collection_count(enemy_list) or 0
        local collected = {}
        for index = 0, math.min(total_raw_enemies, 80) - 1 do
            local enemy_ctx = managed_call(enemy_list, "get_Item", index)
            if enemy_ctx ~= nil then
                local kind_id = scalar(managed_call(enemy_ctx, "get_KindID"))
                local is_ambient = (type(kind_id) == "number" and kind_id >= 80000 and kind_id < 90000)
                if not is_ambient then
                    enemy_count = enemy_count + 1
                    local stage_id = scalar(managed_call(enemy_ctx, "get_CurrentStageID"))
                    local pos = read_context_position(enemy_ctx)
                    local dist = distance_3d(player_pos, pos)
                    local hp, max_hp, _, is_dead = read_health_info(enemy_ctx)
                    if not is_dead then
                        alive_enemy_count = alive_enemy_count + 1
                    end
                    if pos ~= nil or not is_dead then
                        collected[#collected + 1] = {
                            kind_id = kind_id,
                            kind_name = enum_lookup("chainsaw.CharacterKindID", kind_id),
                            stage_id = stage_id,
                            position = pos,
                            distance = dist,
                            health = hp,
                            max_health = max_hp,
                            is_dead = is_dead,
                            is_alert = scalar(managed_call(enemy_ctx, "get_TargetAttention")),
                            is_finding_player = scalar(managed_call(enemy_ctx, "get_TargetFinding")),
                            is_combat_ready = scalar(managed_call(enemy_ctx, "get_IsCombatReady")),
                        }
                    end
                end
            end
        end
        table.sort(collected, function(a, b)
            local a_alive = not a.is_dead
            local b_alive = not b.is_dead
            if a_alive ~= b_alive then
                return a_alive
            end
            local a_elite = a_alive and type(a.max_health) == "number" and a.max_health >= 2500
            local b_elite = b_alive and type(b.max_health) == "number" and b.max_health >= 2500
            if a_elite ~= b_elite then
                return a_elite
            end
            local da = a.distance or 1e9
            local db = b.distance or 1e9
            return da < db
        end)
        for i = 1, math.min(#collected, 15) do
            nearby_enemies[i] = collected[i]
        end
    end

    local partner = {found = false}
    local partner_ctx = managed_call(character_manager, "getPartnerContextRef")
    if partner_ctx ~= nil then
        local kind_id = scalar(managed_call(partner_ctx, "get_KindID"))
        local pos = read_context_position(partner_ctx)
        local hp, max_hp = read_health_info(partner_ctx)
        partner = {
            found = true,
            kind_id = kind_id,
            kind_name = enum_lookup("chainsaw.CharacterKindID", kind_id),
            stage_id = scalar(managed_call(partner_ctx, "get_CurrentStageID")),
            position = pos,
            distance = distance_3d(player_pos, pos),
            health = hp,
            max_health = max_hp,
        }
    end

    return enemy_count, alive_enemy_count, nearby_enemies, partner
end

local function is_same_stage_group(stage_a, stage_b)
    if type(stage_a) ~= "number" or type(stage_b) ~= "number" then
        return false
    end
    return math.floor(stage_a / 100) == math.floor(stage_b / 100)
end

local function read_world_items(player_pos, current_stage_num)
    local ok_dm, dm = pcall(sdk.get_managed_singleton, sdk.game_namespace("DropItemManager"))
    if not ok_dm or dm == nil then
        return nil
    end
    local arr = managed_call(dm, "collectDropItem")
    if arr == nil then
        return nil
    end
    local len = managed_call(arr, "get_Length") or managed_field(arr, "Length")
    if type(len) ~= "number" then
        return nil
    end

    local stage_uncollected_count = 0
    local candidates = {}
    for index = 0, len - 1 do
        local ctx = safe_array_item(arr, index)
        if ctx ~= nil then
            local cnt = scalar(managed_call(ctx, "getCount"))
            if type(cnt) == "number" and cnt > 0 then
                local stg = scalar(managed_call(ctx, "getStageID"))
                if is_same_stage_group(stg, current_stage_num) then
                    stage_uncollected_count = stage_uncollected_count + 1
                    local pos = vec3_to_table(managed_call(ctx, "getPosition"))
                    local dist = distance_3d(player_pos, pos)
                    local item_id = scalar(managed_call(ctx, "getItemID"))
                    candidates[#candidates + 1] = {
                        item_id = item_id,
                        name = resolve_item_name(item_id),
                        count = cnt,
                        stage_id = stg,
                        position = pos,
                        distance = dist,
                        ignore_treasure_map = scalar(managed_call(ctx, "get_IgnoreTreasureMap")),
                    }
                end
            end
        end
    end
    table.sort(candidates, function(a, b)
        local da = a.distance or 1e9
        local db = b.distance or 1e9
        return da < db
    end)
    local nearby_items = {}
    for i = 1, math.min(#candidates, 50) do
        nearby_items[i] = candidates[i]
    end
    return {
        stage_uncollected_count = stage_uncollected_count,
        nearby_items = nearby_items,
    }
end

local function is_nonzero_vec3(pos)
    return pos ~= nil and (math.abs(pos.x) > 1e-4 or math.abs(pos.y) > 1e-4 or math.abs(pos.z) > 1e-4)
end

local function is_vec3_type(tdef)
    if tdef == nil then
        return false
    end
    local ok, fname = pcall(tdef.get_full_name, tdef)
    return ok and (fname == "via.vec3" or fname == "via.Position")
end

local function scan_object_for_vec3(object)
    if object == nil then
        return nil
    end
    local ok_td, definition = pcall(function() return object:get_type_definition() end)
    if not ok_td or definition == nil then
        return nil
    end
    local ok_fn, def_name = pcall(definition.get_full_name, definition)
    if ok_fn and def_name ~= nil and vec3_member_cache[def_name] ~= nil then
        local cached = vec3_member_cache[def_name]
        if cached == false then
            return nil
        end
        local raw = cached.kind == "field"
            and managed_field(object, cached.name)
            or managed_call(object, cached.name)
        local pos = vec3_to_table(raw)
        if is_nonzero_vec3(pos) then
            return pos
        end
        return nil
    end

    local current = definition
    while current ~= nil and current:get_full_name() ~= "System.Object" do
        local ok_m, methods = pcall(current.get_methods, current)
        if ok_m and methods ~= nil then
            for _, method in ipairs(methods) do
                if method:get_num_params() == 0 then
                    local ok_rt, rt = pcall(method.get_return_type, method)
                    if ok_rt and is_vec3_type(rt) then
                        local mname = method:get_name()
                        local pos = vec3_to_table(managed_call(object, mname))
                        if is_nonzero_vec3(pos) then
                            if def_name ~= nil then
                                vec3_member_cache[def_name] = { kind = "method", name = mname }
                            end
                            return pos
                        end
                    end
                end
            end
        end
        local ok_f, fields = pcall(current.get_fields, current)
        if ok_f and fields ~= nil then
            for _, field in ipairs(fields) do
                local ok_ft, ft = pcall(field.get_type, field)
                if ok_ft and is_vec3_type(ft) then
                    local fname = field:get_name()
                    local pos = vec3_to_table(managed_field(object, fname))
                    if is_nonzero_vec3(pos) then
                        if def_name ~= nil then
                            vec3_member_cache[def_name] = { kind = "field", name = fname }
                        end
                        return pos
                    end
                end
            end
        end
        current = current:get_parent_type()
    end

    if def_name ~= nil then
        vec3_member_cache[def_name] = false
    end
    return nil
end

local function extract_gimmick_position(gmk, gimmick_ctx)
    if gimmick_ctx == nil then
        return nil
    end

    -- 1. Live GimmickCore GameObject Transform position (authoritative 3D world coordinates)
    if gmk ~= nil then
        local ctx_id = managed_call(gimmick_ctx, "get_ID") or managed_field(gimmick_ctx, "_ID")
        if ctx_id ~= nil then
            local core = managed_call(gmk, "findGimmick", ctx_id)
            if core ~= nil then
                local go = managed_call(core, "get_GameObject") or managed_call(core, "getGameObject")
                if go ~= nil then
                    local tr = managed_call(go, "get_Transform")
                    local pos = vec3_to_table(managed_call(tr, "get_Position"))
                    if is_nonzero_vec3(pos) then
                        return pos
                    end
                end
                local core_tr = managed_call(core, "get_Transform")
                local pos_tr = vec3_to_table(managed_call(core_tr, "get_Position"))
                if is_nonzero_vec3(pos_tr) then
                    return pos_tr
                end
                local pos_direct = vec3_to_table(managed_call(core, "get_Position"))
                if is_nonzero_vec3(pos_direct) then
                    return pos_direct
                end
                local scanned_core = scan_object_for_vec3(core)
                if scanned_core ~= nil then
                    return scanned_core
                end
            end
        end
    end

    -- 2. MapData coordinates
    local map_data = managed_call(gimmick_ctx, "get_Map") or managed_field(gimmick_ctx, "<Map>k__BackingField")
    if map_data ~= nil then
        local vec = managed_call(map_data, "get_Position")
            or managed_field(map_data, "_Position")
            or managed_field(map_data, "Position")
            or managed_field(map_data, "IconPos")
            or managed_field(map_data, "_IconPos")
            or managed_field(map_data, "Pos")
            or managed_field(map_data, "_Pos")
        local pos = vec3_to_table(vec)
        if is_nonzero_vec3(pos) then
            return pos
        end
        local scanned_map = scan_object_for_vec3(map_data)
        if scanned_map ~= nil then
            return scanned_map
        end
    end

    -- 3. StaticData coordinates
    local static_data = managed_call(gimmick_ctx, "get_Static") or managed_field(gimmick_ctx, "<Static>k__BackingField")
    if static_data ~= nil then
        local vec = managed_call(static_data, "get_Position")
            or managed_field(static_data, "_Position")
            or managed_field(static_data, "Position")
            or managed_field(static_data, "Pos")
            or managed_field(static_data, "_Pos")
        local pos = vec3_to_table(vec)
        if is_nonzero_vec3(pos) then
            return pos
        end
        local scanned_static = scan_object_for_vec3(static_data)
        if scanned_static ~= nil then
            return scanned_static
        end
    end

    -- 4. Context-level vec3 fallback
    return scan_object_for_vec3(gimmick_ctx)
end

local function collect_remaining_gimmicks(gmk, list_field_name, current_stage_num)
    local result = {}
    local list = managed_field(gmk, list_field_name)
    local count = collection_count(list) or 0
    for index = 0, math.min(count, 100) - 1 do
        local item = managed_call(list, "get_Item", index)
        if item ~= nil then
            local done = managed_call(item, "hasDoneForMap")
            if done ~= true then
                local stg = scalar(managed_call(item, "get_Stage"))
                if current_stage_num == nil or is_same_stage_group(stg, current_stage_num) then
                    local gid = scalar(managed_call(item, "getObjectHash")) or (index + 1)
                    result[#result + 1] = {
                        id = gid,
                        stage_id = stg,
                        detected = scalar(managed_call(item, "isDetectedForMap")),
                        position = extract_gimmick_position(gmk, item),
                    }
                end
            end
        end
    end
    return result
end

local function read_collectibles(current_stage_num)
    local ok_gmk, gmk = pcall(sdk.get_managed_singleton, sdk.game_namespace("GimmickManager"))
    if not ok_gmk or gmk == nil then
        return nil
    end
    return {
        blue_coins_destroyed = scalar(managed_call(gmk, "getBlueCoinNum", true)),
        blue_coins_total = scalar(managed_call(gmk, "getAllBlueCoinNum")),
        castellans_destroyed = scalar(managed_call(gmk, "getSrRamonNum", true)),
        castellans_total = scalar(managed_call(gmk, "getAllSrRamonNum")),
        stage_remaining_blue_coins = collect_remaining_gimmicks(gmk, "_BlueCoins", current_stage_num),
        stage_remaining_castellans = collect_remaining_gimmicks(gmk, "_SrRamons", current_stage_num),
    }
end

local function read_files_summary()
    local ok_fm, fm = pcall(sdk.get_managed_singleton, sdk.game_namespace("FileManager"))
    if not ok_fm or fm == nil then
        return nil
    end
    local opened_files = {}
    local seen_ids = {}
    for _, cat in ipairs({1, 2, 3}) do
        local flist = managed_call(fm, "getOpenedFileDataListWithCategory", cat)
        local cnt = collection_count(flist) or 0
        for index = 0, math.min(cnt, 200) - 1 do
            local file_obj = managed_call(flist, "get_Item", index)
            if file_obj ~= nil then
                local fid = scalar(managed_field(file_obj, "<ID>k__BackingField"))
                if type(fid) == "number" and fid ~= 0 and not seen_ids[fid] then
                    seen_ids[fid] = true
                    local guid = managed_call(file_obj, "getTitle")
                        or managed_field(file_obj, "<TitleGuid>k__BackingField")
                    opened_files[#opened_files + 1] = {
                        id = fid,
                        category = cat,
                        title = resolve_message_guid(guid),
                    }
                end
            end
        end
    end
    return {
        opened_file_count = #opened_files,
        opened_files = opened_files,
    }
end

local function json_value(value)
    if value == nil then
        return "null"
    end
    if type(value) == "number" then
        return json_number(value)
    end
    if type(value) == "boolean" then
        return tostring(value)
    end
    if type(value) == "table" then
        local count, max_index, is_array = 0, 0, true
        for key in pairs(value) do
            count = count + 1
            if type(key) ~= "number" or key < 1 or key % 1 ~= 0 then
                is_array = false
            elseif key > max_index then
                max_index = key
            end
        end
        is_array = is_array and count == max_index
        local encoded = {}
        if is_array then
            for index = 1, max_index do
                encoded[#encoded + 1] = json_value(value[index])
            end
            return "[" .. table.concat(encoded, ",") .. "]"
        end
        local keys = {}
        for key in pairs(value) do
            keys[#keys + 1] = key
        end
        table.sort(keys, function(a, b) return tostring(a) < tostring(b) end)
        for _, key in ipairs(keys) do
            encoded[#encoded + 1] = json_string(key) .. ":" .. json_value(value[key])
        end
        return "{" .. table.concat(encoded, ",") .. "}"
    end
    return json_string(tostring(value))
end

local function json_records(records, fields)
    local encoded = {}
    for _, record in ipairs(records or {}) do
        local properties = {}
        for _, field in ipairs(fields) do
            properties[#properties + 1] = json_string(field) .. ":" .. json_value(record[field])
        end
        encoded[#encoded + 1] = "{" .. table.concat(properties, ",") .. "}"
    end
    return "[" .. table.concat(encoded, ",") .. "]"
end

local function write_state(now)
    local state = {
        game = "re4",
        manager_found = false,
        manager_type = nil,
        current_player_method = false,
        player_found = false,
        position = nil,
        heading_yaw_deg = nil,
        camera = nil,
        health = nil,
        max_health = nil,
        health_ratio = nil,
        inventory_found = false,
        inventory = nil,
        weapons = nil,
        inventory_error = nil,
        equipped_weapons = nil,
        current_weapon = nil,
        money_ptas = nil,
        spinel_count = nil,
        quest_progress = nil,
        quest_progress_error = nil,
        stage_id = nil,
        stage_name = nil,
        space_id = nil,
        campaign = nil,
        objective = nil,
        map_state = nil,
        game_rank = nil,
        player_state = nil,
        game_state = nil,
        enemy_count = 0,
        alive_enemy_count = 0,
        nearby_enemies = nil,
        partner = nil,
        world_items = nil,
        collectibles = nil,
        files_summary = nil,
        error = nil,
    }

    local inventory_items, weapon_items
    local ok, err = pcall(function()
        local manager_type = sdk.game_namespace("CharacterManager")
        local manager = sdk.get_managed_singleton(manager_type)
        state.manager_found = manager ~= nil
        state.manager_type = manager_type
        if manager == nil then
            state.error = "character_manager_unavailable"
            return
        end
        state.current_player_method = manager:get_type_definition():get_method("getPlayerContextRef") ~= nil
        local context = managed_call(manager, "getPlayerContextRef")
        if context == nil then
            state.error = "player_context_unavailable"
            return
        end

        state.player_found = true
        state.stage_id = managed_call(context, "get_CurrentStageID")
        local stage_num = tonumber(state.stage_id)
        if stage_num ~= nil then
            state.stage_name = enum_lookup("chainsaw.StageID", stage_num)
        end
        state.space_id = scalar(managed_call(context, "get_CurrentSpaceID"))

        local pos, transform = read_context_position(context)
        state.position = pos
        if transform ~= nil then
            state.heading_yaw_deg = read_heading(transform)
        end
        state.camera = read_camera_state()
        state.health, state.max_health, state.health_ratio = read_health_info(context)

        local stage_identifier
        state.campaign, state.objective, stage_identifier = read_campaign_and_objective()
        state.map_state = read_map_state(stage_identifier)
        state.game_rank = read_game_rank()
        state.player_state = read_player_state(context)
        state.game_state = read_game_state(manager)
        state.spinel_count = state.game_state and state.game_state.spinel_count or nil
        state.enemy_count, state.alive_enemy_count, state.nearby_enemies, state.partner =
            read_enemies_and_partner(manager, state.position)

        if (now - last_slow_poll) >= SLOW_INTERVAL or cached_world_items == nil then
            last_slow_poll = now
            cached_world_items = read_world_items(state.position, stage_num)
            cached_collectibles = read_collectibles(stage_num)
            cached_files_summary = read_files_summary()
        end
        state.world_items = cached_world_items
        state.collectibles = cached_collectibles
        state.files_summary = cached_files_summary

        local inventory_manager = sdk.get_managed_singleton(sdk.game_namespace("InventoryManager"))
        state.money_ptas = managed_call(inventory_manager, "get_CurrPTAS")
        local inventory_ok, inventory_result, weapon_result, current_weapon, equipped_weapons = pcall(function()
            local inventory_controller = find_inventory_controller(inventory_manager, context)
            if inventory_controller == nil then
                return nil, nil, nil, nil
            end
            local items, weapons = inventory_snapshot(inventory_controller)
            local current, equipped = find_equipped_weapon(inventory_controller, weapons, context)
            return items, weapons, current, equipped
        end)
        if inventory_ok then
            inventory_items, weapon_items = inventory_result, weapon_result
            state.current_weapon = current_weapon
            state.equipped_weapons = equipped_weapons
            state.inventory_found = inventory_items ~= nil
        else
            state.inventory_error = tostring(inventory_result)
        end

        local quest_progress, quest_error = read_quest_progress()
        state.quest_progress = quest_progress
        state.quest_progress_error = quest_error

        local missing = {}
        if state.position == nil or state.position.x == nil or state.position.y == nil or state.position.z == nil then
            missing[#missing + 1] = "position"
        end
        if state.heading_yaw_deg == nil then
            missing[#missing + 1] = "heading"
        end
        if state.health == nil then
            missing[#missing + 1] = "health"
        end
        if #missing > 0 then
            state.error = "unavailable: " .. table.concat(missing, ", ")
        end
    end)
    if not ok then
        state.error = tostring(err)
    end

    local pos = "null"
    if state.position ~= nil then
        pos = string.format(
            "{\"x\":%s,\"y\":%s,\"z\":%s}",
            json_number(state.position.x),
            json_number(state.position.y),
            json_number(state.position.z)
        )
    end

    local inventory_json = "null"
    local weapons_json = "null"
    if inventory_items ~= nil then
        inventory_json = json_records(inventory_items, {"item_id", "name", "count", "durability", "broken"})
        weapons_json = json_records(weapon_items, {
            "item_id", "name", "weapon_id", "ammo_id", "ammo_name", "ammo_loaded", "ammo_disp",
            "ammo_tactical", "ammo_in_case", "ammo_item_count", "ammo_max", "custom_levels", "parts_count",
        })
    end

    local core_payload = string.format(
        '"game":"%s","manager_found":%s,"manager_type":%s,"current_player_method":%s,"player_found":%s,"stage_id":%s,"stage_name":%s,"space_id":%s,"position":%s,"heading_yaw_deg":%s,"camera":%s,"health":%s,"max_health":%s,"health_ratio":%s,"money_ptas":%s,"spinel_count":%s,"campaign":%s,"objective":%s,"map_state":%s,"game_rank":%s,"player_state":%s,"game_state":%s,"enemy_count":%s,"alive_enemy_count":%s,"nearby_enemies":%s,"partner":%s,"world_items":%s,"collectibles":%s,"files_summary":%s,"inventory_found":%s,"inventory":%s,"weapons":%s,"current_weapon":%s,"equipped_weapons":%s,"quest_progress":%s,"quest_progress_error":%s,"inventory_error":%s,"error":%s}\n',
        state.game,
        tostring(state.manager_found),
        json_string(state.manager_type),
        tostring(state.current_player_method),
        tostring(state.player_found),
        json_string(state.stage_id),
        json_string(state.stage_name),
        json_value(state.space_id),
        pos,
        json_number(state.heading_yaw_deg),
        json_value(state.camera),
        json_number(state.health),
        json_number(state.max_health),
        json_number(state.health_ratio),
        json_value(state.money_ptas),
        json_value(state.spinel_count),
        json_value(state.campaign),
        json_value(state.objective),
        json_value(state.map_state),
        json_value(state.game_rank),
        json_value(state.player_state),
        json_value(state.game_state),
        json_number(state.enemy_count),
        json_number(state.alive_enemy_count),
        json_value(state.nearby_enemies),
        json_value(state.partner),
        json_value(state.world_items),
        json_value(state.collectibles),
        json_value(state.files_summary),
        tostring(state.inventory_found),
        inventory_json,
        weapons_json,
        json_value(state.current_weapon),
        json_value(state.equipped_weapons),
        json_value(state.quest_progress),
        json_string(state.quest_progress_error),
        json_string(state.inventory_error),
        json_string(state.error)
    )

    if core_payload == last_written_payload and (now - last_flush_clock) < HEARTBEAT_INTERVAL then
        return true, nil
    end

    local body = string.format('{"timestamp":"%s",%s', os.date("!%Y-%m-%dT%H:%M:%SZ"), core_payload)
    local file, open_error = io.open(OUTPUT_PATH, "w")
    if file == nil then
        return false, open_error
    end
    file:write(body)
    file:close()
    last_written_payload = core_payload
    last_flush_clock = now
    return true, nil
end

re.on_pre_application_entry("UpdateBehavior", function()
    local now = os.clock()
    if now - last_poll < POLL_INTERVAL then
        return
    end
    last_poll = now
    local ok, written, err = pcall(write_state, now)
    if not ok then
        log.error("[re4_telemetry] " .. tostring(written))
    elseif not written then
        log.error("[re4_telemetry] unable to write telemetry file: " .. tostring(err))
    end
end)

log.info("[re4_telemetry] loaded; output=" .. OUTPUT_PATH)
