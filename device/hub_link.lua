-- SIM Hub device link for LuatOS. The private provisioning file is not source.
local cfg = require "hub_pair"
local M = {}
local ws, session, hello, failed, last_rx, buffer
local queue, used, retry = {}, {}, 0
local function hex(s)
    return (s:gsub(".",function(c) return string.format("%02x",c:byte()) end))
end
local function bin(s)
    assert(#s%2==0 and not s:find("[^0-9a-f]"))
    return (s:gsub("..",function(c) return string.char(tonumber(c,16)) end))
end
local function mac(key,s)
    return crypto.hmac_sha256(s,key):lower()
end
local function equal(a,b)
    if #a~=#b then return false end
    local d=0
    for i=1,#a do d=d | (a:byte(i) ~ b:byte(i)) end
    return d==0
end
local function nonce()
    return hex(assert(crypto.trng(16)))
end
local function match_sim()
    local ok,id=pcall(mobile.iccid)
    return ok and type(id)=="string" and id~="" and crypto.sha256(id):lower()==cfg.sim
end

M.paired=match_sim
local modes={usb=true,["4g"]=true,auto=true}
local storage="hub_mode_"..cfg.card
local mode=fskv.get(storage)
if not modes[mode] then mode=cfg.card=="CN" and "4g" or "usb" end
local usb_ticks,boot_grace=0,12
local function want_radio()
    return mode=="4g" or (mode=="auto" and boot_grace==0 and usb_ticks==0)
end
function M.usb_active()
    return usb_ticks>0 and mode~="4g"
end
sys.timerLoopStart(function()
    if usb_ticks>0 then usb_ticks=usb_ticks-1 end
    if boot_grace>0 then boot_grace=boot_grace-1 end
end,1000)
local function set_mode(next_mode)
    if modes[next_mode] and next_mode~=mode and fskv.set(storage,next_mode) then
        mode=next_mode
    end
    if not want_radio() and ws then failed=true end
end
local function probe(cmd)
    local n,target=cmd.probe,cmd.management
    if not match_sim() or type(n)~="string" or #n~=24 or not n:match("^%x+$")
       or type(cmd.proof)~="string" or type(target)~="string" then return false end
    if not equal(mac(cfg.key,"usb:"..n..":"..target),cmd.proof) then return false end
    usb_ticks=18
    set_mode(target)
    local reply={type="usb_ready",link_mode=mode,proof=mac(cfg.key,"ok:"..n..":"..mode)}
    uart.write(uart.VUART_0,"SMS_START:"..json.encode(reply)..":SMS_END\r\n")
    return true
end

-- Persist only unconfirmed SMS events. No SIP credentials in the queue.
for i=1,16 do
    local msg=fskv.get("hub_q"..i)
    if type(msg)=="table" and msg.eid then
        used[i]=true
        queue[#queue+1]={slot=i,data=msg}
    end
end
table.sort(queue,function(a,b) return (a.data.timestamp or 0)<(b.data.timestamp or 0) end)
local function remember(data)
    if #queue>=50 then log.error("hub","SMS buffer full");return end
    data.eid=data.eid or nonce()
    local slot
    for i=1,16 do
        if not used[i] then
            if fskv.set("hub_q"..i,data) then slot=i; used[i]=true end
            break
        end
    end
    if not slot then log.warn("hub","SMS pending in RAM only") end
    queue[#queue+1]={slot=slot,data=data}
end
local function ack(id)
    for i,v in ipairs(queue) do
        if v.data.eid==id then
            if v.slot then fskv.del("hub_q"..v.slot);used[v.slot]=nil end
            table.remove(queue,i)
            retry=0
            return
        end
    end
end

local function seal(data)
    local iv=assert(crypto.trng(16))
    local ct=assert(crypto.cipher_encrypt("AES-128-CBC","PKCS7",assert(json.encode(data)),session.tx,iv))
    session.sent=session.sent+1
    local body=session.sent..":"..hex(iv)..":"..hex(ct)
    return body..":"..mac(session.sign,body)
end
local function unpack_frame(frame)
    assert(#frame<1024)
    local body,tag=frame:match("^(.+):(%x+)$")
    assert(body and equal(mac(session.verify,body),tag))
    local seq,iv,ct=body:match("^(%d+):(%x+):(%x+)$")
    assert(tonumber(seq)==session.received+1)
    local part=assert(crypto.cipher_decrypt("AES-128-CBC","PKCS7",bin(ct),session.rx,bin(iv)))
    session.received=session.received+1
    assert(part:sub(1,1)=="." or part:sub(1,1)=="+")
    buffer=buffer..part:sub(2)
    assert(#buffer<=8192)
    if part:sub(1,1)=="+" then return end
    local cmd=assert(json.decode(buffer))
    buffer=""
    return cmd
end
function M.online()
    return session~=nil and not failed
end
local function transmit(data)
    if not M.online() then return false end
    local ok,res=pcall(function()
        if not match_sim() then return false end
        if data.type=="status_response" then
            data.pulse_v1=true
            session.sip=data.sip_registered
        end
        if data.type=="_pulse" then
            session.sent=session.sent+1
            return ws:send("!"..mac(session.sign,"pulse:"..session.sent):sub(1,32))
        end
        return ws:send(seal(data))
    end)
    if not ok or not res then failed=true;return false end
    return true
end
function M.event(data)
    if data.type=="status_response" then data.link_mode=mode end
    if data.type=="incoming_sms" or data.type=="sms_send_result" then
        if data.type=="incoming_sms" and not match_sim() then
            log.warn("hub","unpaired SIM, SMS not forwarded")
            return true
        end
        remember(data)
    end
    if not M.online() then return false end
    -- SIP audio is carried by RTP. Never put PCM on the control socket.
    if data.type:match("^call_record_") or data.type=="heartbeat" then return true end
    return transmit(data)
end

local allowed={get_status=true,set_call_config=true,send_sms=true,hangup_call=true,
    reboot_mcu=true,reset_stack=true,event_ack=true}
function M.consume(cmd,remote)
    if not remote then
        if cmd.action=="get_status" and not probe(cmd) then return true end
        if not M.usb_active() or M.online() or not match_sim() then return true end
        if cmd.action=="refresh_sip" then sys.publish("SIP_CMD","hub_refresh");return true end
    elseif cmd.action=="get_status" and cmd.management and cmd.management~="usb" then
        set_mode(cmd.management)
    end
    if cmd.action=="event_ack" then ack(cmd.eid);return true end
    if remote and not allowed[cmd.action] then return true end
    if not remote and cmd.action=="get_status" and queue[1] then
        sys.timerStart(function()
            if not M.online() and M.usb_active() and queue[1] then
                local data=queue[1].data
                uart.write(uart.VUART_0,"SMS_START:"..json.encode(data)..":SMS_END\r\n")
            end
        end,100)
    end
    if cmd.action=="send_sms" then
        if not match_sim() then return true end
        local id=cmd.request_id
        if type(id)~="string" or #id~=32 or not id:match("^%x+$") or
           type(cmd.to)~="string" or not cmd.to:match("^%+?%d+$") or #cmd.to>19 or
           type(cmd.content)~="string" or #cmd.content>2048 then return true end
        local seen=fskv.get("hub_sent") or {}
        for _,v in ipairs(seen) do if v==id then return true end end
        table.insert(seen,id)
        if #seen>32 then table.remove(seen,1) end
        if not fskv.set("hub_sent",seen) then
            send_to_uart({type="sms_send_result",success=false,request_id=id})
            return true
        end
    end
    return false
end
local function receive(data)
    assert(match_sim())
    if not session then
        local sn,proof=data:match("^(%x+):(%x+)$")
        assert(hello and sn and #sn==32)
        local context="hub1:"..cfg.card..":"..hello..":"..sn
        assert(equal(mac(cfg.key,"server:"..context),proof))
        local master=bin(mac(cfg.key,context))
        session={tx=bin(mac(master,"up-aes")):sub(1,16),rx=bin(mac(master,"down-aes")):sub(1,16),
                 sign=bin(mac(master,"up-mac")),verify=bin(mac(master,"down-mac")),sent=0,received=0}
        log.info("hub","4G server verified, sending device status")
        process_uart_command({action="get_status"},true)
        return
    end
    if session.lite and data:sub(1,1)=="!" then
        local seq=session.received+1
        assert(buffer=="" and equal(data,"!"..mac(session.verify,"pulse:"..seq):sub(1,32)))
        session.received=seq
        return
    end
    local cmd=unpack_frame(data)
    if cmd then
        if cmd.action=="get_status" and cmd.pulse_v1==true then session.lite=true end
        if cmd.action=="refresh_sip" then
            if session.lite then sys.publish("SIP_CMD","hub_refresh") end
            return
        end
        if cmd.action=="ping" then
            if not session.ready then log.info("hub","4G management online");session.ready=true end
            return
        end
        process_uart_command(cmd,true)
    end
end
local function handle(client,event,data)
    if client~=ws or failed then return end
    if event=="conack" then
        hello=nonce()
        assert(client:send(hello))
    elseif event=="recv" then
        receive(data)
        last_rx=0
    elseif event=="disconnect" or event=="error" then failed=true end
end
local function connect()
    assert(cfg.url:match("^wss://") and #cfg.key==64)
    assert(match_sim())
    ws=assert(websocket.create(socket.LWIP_GP,cfg.url,75))
    ws:on(function(...)
        if not pcall(handle,...) then
            log.warn("hub","4G session failed",session and "frame" or "handshake")
            failed=true
        end
    end)
    assert(ws:connect())
end
sys.taskInit(function()
    local delay=2
    while true do
        while not want_radio() do delay=2; sys.wait(1000) end
        session,hello,failed,last_rx,buffer=nil,nil,false,0,""
        if not websocket or not websocket.create or not crypto or not crypto.cipher_encrypt
           or not crypto.cipher_decrypt or not crypto.trng or not crypto.hmac_sha256 then
            log.error("hub","core needs websocket and crypto support")
            failed=true
        elseif not match_sim() then
            log.warn("hub","waiting for paired SIM")
            failed=true
        elseif not pcall(connect) then failed=true end
        local age=0
        while not failed do
            sys.wait(1000)
            age=age+1
            last_rx=last_rx+1
            if last_rx>(session and 55 or 20) then failed=true end
            if M.online() then
                delay=2
                -- SMS and call events bypass the idle timer. Keep legacy
                -- status cadence unless the server negotiated compact pulses.
                local changed=M.sip_status and session.sip~=M.sip_status()
                if changed or age%(session.lite and 600 or 20)==0 then
                    process_uart_command({action="get_status"},true)
                elseif session.lite and age%40==0 then
                    transmit({type="_pulse"})
                end
                if retry<=0 and queue[1] then transmit(queue[1].data);retry=10 end
                retry=retry-1
            end
        end
        local old=ws
        ws,session=nil,nil
        if old then pcall(function() old:close() end) end
        if want_radio() then
            log.warn("hub","4G link unavailable, retry in seconds",delay)
            for _=1,delay do
                if not want_radio() then break end
                sys.wait(1000)
            end
            delay=math.min(delay*2,60)
        end
    end
end)
return M
