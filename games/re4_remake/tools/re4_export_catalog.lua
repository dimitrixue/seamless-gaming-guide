local OUTPUT_PATH = "re4_catalog.json"
local export_done = false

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

local function scalar(value)
    local value_type = type(value)
    if value_type == "number" or value_type == "boolean" or value_type == "string" then
        return value
    end
    return nil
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
    local s = tostring(value)
    s = s:gsub("\\", "\\\\"):gsub('"', '\\"'):gsub("\r", "\\r"):gsub("\n", "\\n"):gsub("\t", "\\t")
    return '"' .. s .. '"'
end

local function json_value(value, depth)
    depth = depth or 0
    if depth > 10 then
        return json_string("<max_depth>")
    end
    if value == nil then
        return "null"
    end
    local t = type(value)
    if t == "number" then
        return json_number(value)
    end
    if t == "boolean" then
        return tostring(value)
    end
    if t == "string" then
        return json_string(value)
    end
    if t == "table" then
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
                encoded[#encoded + 1] = json_value(value[index], depth + 1)
            end
            return "[" .. table.concat(encoded, ",") .. "]"
        end
        local keys = {}
        for key in pairs(value) do
            keys[#keys + 1] = key
        end
        table.sort(keys, function(a, b) return tostring(a) < tostring(b) end)
        for _, key in ipairs(keys) do
            encoded[#encoded + 1] = json_string(key) .. ":" .. json_value(value[key], depth + 1)
        end
        return "{" .. table.concat(encoded, ",") .. "}"
    end
    return json_string(tostring(value))
end

local function find_message_get_method()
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
                    return method
                end
            end
        end
    end
    return nil
end

local function resolve_guid(msg_get_method, guid)
    if msg_get_method == nil or guid == nil then
        return nil
    end
    local ok, text = pcall(function()
        return msg_get_method:call(nil, guid)
    end)
    if ok and type(text) == "string" and text ~= "" then
        return text
    end
    return nil
end

local function read_enum_entries(enum_name, positive_only)
    local def = sdk.find_type_definition(enum_name)
    local entries = {}
    if def == nil then
        return entries
    end
    local ok_f, fields = pcall(def.get_fields, def)
    if not ok_f or fields == nil then
        return entries
    end
    for _, field in ipairs(fields) do
        local ok_v, val = pcall(function() return field:get_data(nil) end)
        if ok_v and type(val) == "number" then
            if not positive_only or val > 0 then
                entries[#entries + 1] = {
                    id = val,
                    enum_name = field:get_name(),
                }
            end
        end
    end
    table.sort(entries, function(a, b)
        if a.id == b.id then
            return a.enum_name < b.enum_name
        end
        return a.id < b.id
    end)
    return entries
end

local function export_items(msg_get_method)
    local entries = read_enum_entries("chainsaw.ItemID", true)
    local msg_mgr = nil
    local ok_im, im = pcall(sdk.get_managed_singleton, sdk.game_namespace("ItemManager"))
    if ok_im and im ~= nil then
        msg_mgr = managed_call(im, "get_ItemMessageManager")
    end
    if msg_mgr == nil then
        return entries
    end
    for _, entry in ipairs(entries) do
        local name_guid = managed_call(msg_mgr, "getItemNameMsgId", entry.id)
        local cap_guid = managed_call(msg_mgr, "getItemCaptionMsgId", entry.id)
        entry.name = resolve_guid(msg_get_method, name_guid)
        entry.caption = resolve_guid(msg_get_method, cap_guid)
    end
    return entries
end

local function export_purposes(msg_get_method)
    local entries = read_enum_entries("chainsaw.gui.PurposeID", true)
    local ok_pm, pm = pcall(sdk.get_managed_singleton, sdk.game_namespace("PurposeManager"))
    if not ok_pm or pm == nil then
        return entries
    end
    for _, entry in ipairs(entries) do
        local guid = managed_call(pm, "getPurposeAsGuid", entry.id)
        entry.text = resolve_guid(msg_get_method, guid)
    end
    return entries
end

local function export_quests()
    local entries = read_enum_entries("chainsaw.QuestID", true)
    local by_id = {}
    for _, entry in ipairs(entries) do
        by_id[entry.id] = entry
    end
    local ok_qm, qm = pcall(sdk.get_managed_singleton, sdk.game_namespace("QuestManager"))
    if ok_qm and qm ~= nil then
        local orders = managed_call(qm, "get_Orders")
        local count = managed_call(orders, "get_Count")
        if type(count) == "number" then
            for index = 0, count - 1 do
                local order = managed_call(orders, "get_Item", index)
                if order ~= nil then
                    local qid = scalar(managed_call(order, "get_QID"))
                    if type(qid) == "number" then
                        local target = by_id[qid]
                        if target == nil then
                            target = {id = qid, enum_name = nil}
                            entries[#entries + 1] = target
                            by_id[qid] = target
                        end
                        target.file_id = scalar(managed_call(order, "get_FileId"))
                        target.quest_kind = scalar(managed_call(order, "get_Kind"))
                        target.complete_hint = scalar(managed_call(order, "getQuestCompleteHintString"))
                        target.clear_hint_pos_text = scalar(managed_call(order, "getQuestClearHintPositionString"))
                    end
                end
            end
        end
    end
    return entries
end

local function run_export()
    export_done = true
    local msg_get_method = find_message_get_method()
    local catalog = {
        timestamp = os.date("!%Y-%m-%dT%H:%M:%SZ"),
        game = "re4",
        export_error = nil,
        items = nil,
        purposes = nil,
        chapters = nil,
        stages = nil,
        weapons = nil,
        characters = nil,
        quests = nil,
        difficulties = nil,
        map_scenes = nil,
    }

    local ok, err = pcall(function()
        catalog.items = export_items(msg_get_method)
        catalog.purposes = export_purposes(msg_get_method)
        catalog.chapters = read_enum_entries("chainsaw.ChapterID", false)
        catalog.stages = read_enum_entries("chainsaw.StageID", false)
        catalog.weapons = read_enum_entries("chainsaw.WeaponID", false)
        catalog.characters = read_enum_entries("chainsaw.CharacterKindID", false)
        catalog.quests = export_quests()
        catalog.difficulties = read_enum_entries("chainsaw.CampaignManager.Difficulty", false)
        catalog.map_scenes = read_enum_entries("chainsaw.MapDefine.MapSceneID", false)
    end)
    if not ok then
        catalog.export_error = tostring(err)
        log.error("[re4_export_catalog] export error: " .. tostring(err))
    end

    local encoded = json_value(catalog, 0) .. "\n"
    local file, open_err = io.open(OUTPUT_PATH, "w")
    if file == nil then
        log.error("[re4_export_catalog] unable to write " .. OUTPUT_PATH .. ": " .. tostring(open_err))
        return
    end
    file:write(encoded)
    file:close()
    log.info("[re4_export_catalog] catalog exported to " .. OUTPUT_PATH)
end

re.on_pre_application_entry("UpdateBehavior", function()
    if export_done then
        return
    end
    local ok, ready = pcall(function()
        local mgr = sdk.get_managed_singleton(sdk.game_namespace("CharacterManager"))
        if mgr == nil then
            return false
        end
        return managed_call(mgr, "getPlayerContextRef") ~= nil
    end)
    if ok and ready then
        run_export()
    end
end)

log.info("[re4_export_catalog] armed; waiting for active player context")
