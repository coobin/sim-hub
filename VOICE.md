# 网页语音接入

启用前请确保 Asterisk 已能独立通过本地模组发起和结束通话。仅适用于配套串口固件。此版本未提供运营商网关、SIP 密码或通用 PBX 安装器。

1. 为每张卡设置 SIM_SHA256_CN、SIM_SHA256_UK、SIM_SHA256_HK，值为模组上报的原始 ICCID 字符串的 SHA-256 小写十六进制值，不加换行。可通过 NUMBER_UK 等补充无法自行读取的本机号码。建议首次仅查询设备状态，核实对应关系后再开启发送与外呼。
2. 如需下发账号，用 SIP_CN 指定一行 JSON，包含 sip_server_addr、sip_server_port、sip_domain、sip_username、sip_password 和 remote_sip_uri。仅限设备已支持这些字段时使用。变更配置可能使模组重启。关闭通话时将清空下发的账号、密码和目标，未配置该变量的设备需单独在 PBX 停用。BARK_URL_CN、BARK_KEY_CN 等可覆盖全局地址和密钥。
3. 使用同机 Asterisk 的 app_audiosocket 和本地分机，启用 AUDIO_SOCKET=1。TCP 16289 仅限本机 PBX，禁止把 PCM 端口映射到公网。反向代理需将 /api/voice 的 WebSocket 升级请求转发至控制台，保持原始 Origin，并确保 OIDC_CALLBACK 与页面同源。浏览器需要 HTTPS 和麦克风授权。网页使用单通话会话，PCM 为 8 kHz、单声道、有符号 16 位小端，每帧 20 ms。
4. 将专用共享目录同时映射到控制台 data/live/bridge 与 PBX 的 /recordings，将其 outgoing 子目录挂载为 PBX 的呼叫文件目录。两个进程需具备读写权限。只允许受信任服务访问此目录，写入呼叫文件能够发起真实呼叫。呼叫文件的创建目录与 outgoing 必须在同一文件系统。
5. 外呼使用 Local/数字@web-out/n。拨号计划应校验 WEBTIME 时效、目标号段与 calls-disabled 标记，保留 WEBRID 作为本次唯一 ID，使用配套签名把 ID 传给模组。应答后呼叫文件启动 AudioSocket。网页取消后应立即释放手机侧和模组侧通话。手机 SIP 分机的挂断处理器需把此次 ID 写到 phone-ended。禁止使用任意号码直通的开放中继。
6. 呼入时用模组返回的 web_pickup_key.recording_id 作为关联键，与手机分机并行等待 pickup-关联键 文件。网页应答后，PBX 读取该文件的 36 字节 UUID，执行 Answer() 和 AudioSocket(UUID,127.0.0.1:16289)。文件未出现时不能提前接通。caller-关联键 用于关联来电号码。若启用录音，PBX 应以关联键为文件名生成 WAV 并遵守 enabled 标记。通话需要遵守当地录音告知要求。
7. 宿主机监控程序需按[部署说明](DEPLOY.md#网页通话与离线提醒)提供 phone-status。联调时先做本机 Echo 测试，再用可控号码测试呼入、接通前挂断、双向音量、录音、重新拨号。不要在自动化测试里使用运营商号码。

手机端状态采集示例（由宿主机定时运行，每 15 秒一次）

```sh
python3 tools/phone_status.py example-phone ./pbx-share --container example-pbx --modem 601
```

用 --modem 601 让采集程序同时写入 modem-status。页面分别显示手机 SIP 直连分机与模组 601 的可达性，两项离线提醒分别设置。手机提醒默认关闭，只对直连分机连续两分钟不可达告警，iOS 后台暂停注册也可能触发。官方 Linphone 账号和 YakPhone 短信通知的状态无法由手机分机推断。模组或服务器任一侧明确报告模组掉线持续两分钟时，已启用提醒的 CN 线路会尝试通知。

设置 `CN_SIP_RECOVERY=1` 启用 CN 自动恢复。只在模组仍驻网、明确报告未注册、没有通话或待确认短信、近期没有操作且未来一分钟内无定时发送任务时尝试。重置期间线路会短暂中断。采集结果超过 50 秒视为未知。

- 仅 USB 语音模式下，模组报告 USB 语音网卡未就绪时，控制台可通过 `usb-qualify` 请求主机采集程序提前向指定分机发送一次 OPTIONS。采集程序只使用 `--modem` 配置的分机，不读取文件内容。请同时更新主机上的 `tools/phone_status.py` 和 `tools/sip_usb.py`。
- 已配对的 USB 管理通道持续可用、模组语音网卡未就绪且 Asterisk 明确报告模组离线满 30 秒后，仅重置网络协议栈。重置后若双方连续两分钟确认 USB 语音正常，新的故障可再次恢复，两次重置至少间隔 15 分钟。持续未恢复的故障和其他语音模式仍至少间隔一小时。离线通知的两分钟阈值不变。
- 主机通过 USB 接口上的 SIP 入站包计数跟踪模组换址。旧地址收到 PBX 发出的探测包时，连接跟踪的剩余时间也会变长，不能仅凭这个时间切换路由。

## 来电屏蔽与自动接听

在 CN 来电分支中，将 SIP Call-ID 的 MD5 小写值设为 RID。确认串口的 web_pickup_key 与其一致。未屏蔽的来电先写 ring-RID 再写 caller-RID。屏蔽时仍写入可识别的号码和已配置的线路尾号，跳过 ring-RID。设置了规则时等待号码关联最多两秒，超时按仅网页接听处理，避免提前拨出。没有规则时保持原流程。在组装所有手机端目标之后、Dial 之前插入以下判断。请对应调整共享目录和上下文名称。

```ini
 same => n,ExecIf($["${STAT(e,/recordings/filter-active)}"="1" & "${STAT(e,/recordings/ring-${RID})}"!="1"]?Set(TARGETS=Local/7${RID}@web-pickup/n))
 same => n,Dial(${TARGETS},60)
```

网页分支先检查 pickup-RID 再决定是否自动接听。仅在同时存在 ring-RID 和 auto-delay 时允许自动接听，延迟秒数取自 auto-delay，每声按五秒计算。手动接听优先。自动接听后可保持线路并录音，直至对端或网页挂断。关闭自动接听时不创建 auto-delay。接入前可用隔离的 Local 通道把 TARGETS 输出到测试变量，分别验证无规则、有规则未匹配、匹配三种情况。

## 和多号来电显示

控制台按原始号码识别 CN 和多号前缀。写入 `caller-RID` 前先移除一次前缀，再校验对方号码。配置了线路尾号时会先写 `line-RID`。在 `bridge-caller` 成功读取并校验号码、设置 `CALLERID(num)` 与 `CALLERID(name)` 后调用 [来显处理器](pbx/incoming.conf) 中的 `Gosub(hub-line-name,s,1)`。它只在显示名中追加线路尾号，不改变主叫号码。若其他分支会重新设置来显，使用继承变量传递该显示名。匿名或格式无效时继续使用原有匿名分支。

从手机 SIP 客户端使用和多号外呼时，手动拨 `125831` 加目标号码。不要在路由、签名或模组拨号前删去前缀。手机系统的通讯录可能覆盖 SIP 显示名，按收到的纯号码直接回拨时需自行添加前缀。

## Linphone 开关

安装 [linphone.conf](pbx/linphone.conf) 为 `hub-linphone.conf`，在 `extensions.conf` 顶层加入 `#include hub-linphone.conf`。应用通过共享目录的 `linphone-enabled` 标记允许转接，只有 CN 通话与 Linphone 两个开关都打开时才写入。关闭后标记消失，无需重新加载拨号计划。请先配置 `AUDIO_SOCKET=1` 和共享目录。切换时保持当前通话空闲。

- 在受信任的模组来电上下文中按上文取得 RID，设置 `__HUB_RING_ID`，并用实际直连分机名读取 HANDSET。以下子程序统一处理网页、手机、Linphone 与屏蔽规则，替换原有 TARGETS 和重复的屏蔽判断。
- 在 Linphone 的 Local 分支和任何转接测试分机执行 Dial 前加 `Gosub(hub-require-linphone,s,1)`。保留原有的号码透传、录音和拒接处理器。
- 专用外呼分机使用新文件的 `linphone-outgoing` 上下文，删除旧同名上下文，不要直接包含 `hub-handset`。此分机仍可注册，关闭时不允许拨号。开启时仍由 `hub-handset` 限制号码。手机直连分机保留原有独立的上下文。

```ini
 same => n,Set(__HUB_RING_ID=${RID})
 same => n,Set(HANDSET=${PJSIP_DIAL_CONTACTS(example-phone)})
 same => n,Gosub(hub-cn-targets,s,1)
 same => n,Dial(${TARGETS},60)
```

## Linphone 拒接来电

当网页与 Linphone 同时振铃时，可引入 [拒接处理器](pbx/incoming.conf)。在共享目录预建 `linphone-declined` 文件，初始内容为 32 个 ASCII 零，权限与 `phone-ended` 相同。将示例保存为 Asterisk 配置目录下的 `hub-incoming.conf`，在 `extensions.conf` 包含它。

```ini
#include hub-incoming.conf

; 在模组来电通道创建并行分支前执行。RID 必须与模组上报的 web_pickup_key 一致。
 same => n,Set(__HUB_RING_ID=${RID})

; 仅在单独拨打 Linphone 的 Local 通道上、Dial 之前执行。
 same => n,Set(CHANNEL(hangup_handler_push)=hub-linphone-end,s,1(${HUB_RING_ID}))
```

处理器只接受该分支返回的 SIP 603。忙线、无应答、鉴权失败或手机掉线时，网页仍可接听。控制台在 10 秒内核对关联键，仅对仍在响铃、未被屏蔽且网页尚未接听的 CN 来电下发带通话 ID 的挂断指令。重试前会重新检查通话状态。此功能需要模组的管理通道在线。

## 手机 SIP 外呼

要通过 SIM 拨号，软电话需要将呼叫送到受信任的自建 PBX 账号。接收入站转接的外部账号没有外呼权限。不要按公网 SIP 的 From 字段开放中继。

[拨号计划示例](pbx/outgoing.conf) 提供手机端路由、接通和结束处理。将它包含到 Asterisk 配置中，仅给经过认证的手机分机上下文添加 `include => hub-handset`。需要已有的 sim-out 上下文和配套签名逻辑。将共享目录挂载到 /recordings，初次安装时创建内容为 32 个 ASCII 零的 phone-ended 文件，确保电话服务有写权限，控制台有读权限。

在 sim-out 生成一个每次唯一的 32 位小写十六进制 RID，检查通话开关，仅对 PJSIP 手机呼叫执行下列步骤。网页 AudioSocket 通道保留原应答时机。

```ini
 same => n,ExecIf($["${CHANNEL(channeltype)}"="PJSIP"]?Gosub(hub-prepare-phone,s,1(${RID})))
```

手机与 PBX 先接通，然后执行签名拨号并提供回铃音。因此手机开始计时只表示 PBX 已接通。手机挂断后，服务器通过挂断处理器记录 RID。若 CN 仍有相同编号的 SIP 外呼，控制台发送挂断命令，未收到断开事件时每隔 750 毫秒重试，最多发送三次。不同通话编号、呼入或网页呼叫不会被该标记结束。

支持国内手机号、带区号固定电话、400 和以 1 或 9 开头的五位服务号码。可在有效号码前加一次 `125831`。签名和蜂窝拨号均保留完整数字。模组脚本也需支持这一规则，原 1.1.4 不支持，参考实现从 1.1.5 起支持。运营商是否接受该拨法取决于对应线路的业务开通情况。

## 蜂窝低流量模式

仅适用于启用了短心跳的 1.2.1 模组和对应服务端。为模组单独配置 Asterisk AOR，将 `qualify_frequency` 设为 120 秒，`maximum_expiration` 设为 900 秒。保留旧设备默认的 90 秒有效期。不要对手机端分机套用这些参数。

模组通过同一 UDP 套接字每 15 秒发一个 CRLF 小包维持 NAT 映射，仍应答服务端的 OPTIONS。正常按协商有效期提前 30 秒续注册。若连续约 150 秒收不到 OPTIONS，模组空闲时主动重新注册。服务端检测到分机离线时也可通过设备管理连接要求空闲模组提前续注册。语音编码和 20 毫秒音频帧保持不变。

上线后先检查设备和分机在线，待机至少 15 分钟再检查一次，确认续注册后仍可收短信、转接来电。UDP 保活效果和移动网络有关。状态长时间失联时恢复之前的固件和 AOR 配置。计费流量还包括 TLS、重连和通话，按运营商用量核对。

## USB 语音部署

CN 配套脚本 1.4.1 将 SIP 和 RTP 绑定到同一块网卡。管理通道负责短信与设备指令，独立于语音。设备上报 `sip_path` 表示偏好，`sip_active` 表示已注册的路径。USB 选项还要求已配对串口和 USB 网卡同时可用。旧脚本继续使用原有 SIP 参数。

- USB 模式只连接本机 PBX，断线后等待恢复。模组 SIP 离线提醒仍有效，控制台不会因纯 USB 链路故障反复重启模组。
- 4G 模式使用原分机配置及移动数据。自动模式优先 USB，供电正常且移动数据可用时才可回退。注册失败后会留出重试间隔。切换时需保持线路空闲。
- 模组仍需 SIM 驻网和 VoLTE。只接电源不能建立 USB 语音。开启 USB 语音不会关闭蜂窝数据业务。

在 Linux 主机上为专用 USB 物理口建立固定地址的 NetworkManager 配置，禁用默认路由和 DHCP。主机与模组的 USB 端地址需与所用脚本一致。Asterisk 监听本机已有的 UDP 地址，配置相应的本地网段、对称 RTP 和禁止直连媒体。手机端账号保持原配置。

使用独立的主机服务运行 `tools/sip_usb.py`，按 `--help` 指定 USB 插槽、主机 USB 地址、PBX 地址、允许的模组私网地址范围和端口。服务使用 Linux 路由、iptables 和连接跟踪，需要主机网络管理权限。不要给网页容器增加这些权限。服务只为 USB 邻居中发起指定 SIP 流的模组设置单地址返回路由，并对 SIP 和双向 RTP/RTCP 映射地址。端口范围应匹配 PBX 和模组的实际配置。仅验证 SIP 注册无法证明音频正常，需要检查两个方向的 RTP 与 PBX 音频输入。

配套模组的首个 RTP 端口为 `40000`，后续每通递增 2，到 `65534` 后从 `1024` 重新开始。相邻的奇数端口用于 RTCP。更新主机脚本时请移除旧的 `--module-rtp 40000:40001` 限制。默认的 `1024:65535` 只匹配专用 USB 接口上已识别的单个模组地址，PBX 一侧仍限于 `--rtp` 指定的端口范围。无需在路由器上开放模组端口。验证时连续测试至少两次，确认换端口后仍有双向音频。

`mobile.dataTraffic()` 的开机计数在实测中也随 USB 本地回环增长。请勿据此推算运营商月度计费量。
