# HSP QA fixed-IP proxy (Oracle Always Free VM + SSH SOCKS5)

> This published copy uses placeholders for the team's own server: `<FIXED_IP>` (the reserved address on HSP's allow
> list), `<HOST_KEY_FINGERPRINT>` and `<HOST_PUBLIC_KEY>`. To run against HSP QA yourself you need an address of your
> own on HSP's allow list; the steps below show one way to get a fixed one. Without it, see "Try it without HSP
> access" in the [README](../README.md#try-it-without-hsp-access).

HSP QA (the Agentic Payment MCP server `https://mcp-qa.hashkeymerchant.com/` that every payment of this repository goes through) accepts only source IPs on its Cloudflare allow list. So we attach a reserved public IP to one free VM, and from each person's Mac an SSH SOCKS5 tunnel sends **only HSP calls** out through that IP. Everyday browsing and other apps keep their normal connection.

```
Mac (HSP client) ─ socks5h://127.0.0.1:1080 ─ SSH ─▶ hsp-qa-vm (<FIXED_IP>) ─▶ HSP QA
Mac (every other app) ─────────────────────────────▶ normal connection
```

Status on 2026-12-02: HSP QA answered through this tunnel, its eight MCP tool definitions matched the recorded ones,
and a real test order was created and quoted (`scripts/hsp-check.py`, `--create-order`). The tunnel is needed every
time the service or a script talks to HSP.

## Setup (created 2026-11-30)

| Item | Value |
|---|---|
| Region | Japan East (Tokyo) · `ap-tokyo-1` · NRT (tenancy home region) |
| VM | `hsp-qa-vm` · `VM.Standard.E2.1.Micro` (Always Free) · 1 GB memory · AD-1 |
| Image | Canonical Ubuntu 24.04 Minimal (`2026.11.05-0`) |
| Boot disk | Default 46.6 GB (within the 200 GB of free block storage) |
| Network | VCN `hsp-qa-vcn` · public subnet `hsp-qa-public-subnet` (10.0.0.0/24) · internet gateway · route 0.0.0.0/0 → IGW |
| Reserved public IP | `hsp-qa-ip` = **<FIXED_IP>** → attached to the VM's primary VNIC (private 10.0.0.30) |
| Admin account | `ubuntu` · key `~/.ssh/hsp-qa-vm_ed25519` (only on this Mac) |
| Host key | ED25519 `<HOST_KEY_FINGERPRINT>` (`~/.ssh/hsp-qa-vm_known_hosts`) |
| Collaborator account | `collab` · no shell, port forwarding only |

Cost:
- The VM, disk and VCN are within Always Free.
- Oracle's price list has no charge for the public IP.
- The console's "estimated cost" screen shows the boot disk at the list price of $2.76/month, but that screen itself says it does not apply tier (free allowance) pricing.
- Nothing is charged unless the account is upgraded to paid.

## My Mac (admin)

Start (listens on `127.0.0.1:1080` only):

```bash
ssh -f -N -M -S ~/.ssh/hsp-qa-vm.ctl -D 127.0.0.1:1080 -i ~/.ssh/hsp-qa-vm_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=~/.ssh/hsp-qa-vm_known_hosts -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 ubuntu@<FIXED_IP>
```

Status:

```bash
ssh -S ~/.ssh/hsp-qa-vm.ctl -O check ubuntu@<FIXED_IP>
```

Stop:

```bash
ssh -S ~/.ssh/hsp-qa-vm.ctl -O exit ubuntu@<FIXED_IP>
```

Check the source IP — `{"ip":"<FIXED_IP>"}` means it works.

```bash
curl --noproxy "" --proxy socks5h://127.0.0.1:1080 'https://api.ipify.org?format=json'
```

Proxy address for clients that call HSP: **`socks5h://127.0.0.1:1080`**
- This repository (AgentPort · Delego and the scripts): `HSP_PROXY_URL=socks5h://127.0.0.1:1080` is the default of `scripts/_env.sh` and of `.env.example`. Only HSP calls go through the proxy; the payment-chain and review-chain nodes are reached directly (needs `httpx[socks]`, which `scripts/setup.sh` installs). Without the tunnel the service still starts, and paid calls answer `hsp_unreachable`.
- Access check: `.venv/bin/python scripts/hsp-check.py --proxy socks5h://127.0.0.1:1080` (the `egress IP` line shows the address HSP sees; `initialize` and `tools/list` show that HSP answered)
- curl: `--proxy socks5h://127.0.0.1:1080`. The `h` makes the VM resolve DNS too.

The tunnel can drop when the Mac sleeps or the network changes. When it drops, ssh exits on its own within about 90 seconds; just run the start command again. Collaborators use the auto-reconnect setup in ④ instead, which restarts the tunnel by itself.

## Collaborators

Order: the collaborator creates a key and sends the one-line public key → I register it → the collaborator turns on the proxy and checks the IP.
- Nothing needs to be installed on the collaborator's Mac.
- The two messages below are written without markdown so they can be pasted into a messenger as is.

### ① First message to send

```text
[HSP QA fixed-IP proxy] Step 1: send your SSH key

The HSP QA API can only be called from allowed IPs, so we send HSP requests out through a fixed-IP server (<FIXED_IP>) used as an SSH proxy. All you need is the Mac's built-in Terminal; there is nothing to install.

1) Create an SSH key just for this (paste into Terminal)
ssh-keygen -t ed25519 -f ~/.ssh/hsp-qa-collab_ed25519 -C hsp-qa-collab
- You can leave the passphrase empty by pressing Enter twice. If you set one, you'll be asked for it every time you turn on the proxy.
- If you see "Overwrite (y/n)?", a file with the same name already exists. Press n and let me know.

2) Copy the public key to the clipboard and paste it into this chat
pbcopy < ~/.ssh/hsp-qa-collab_ed25519.pub
- It's a single line that starts with ssh-ed25519 and ends with hsp-qa-collab.
- Never send the file without .pub (that's your private key).

Once it's registered, I'll send you how to turn on the proxy.
```

### ② Register the received public key (my Mac)

Copy only the `ssh-ed25519 … hsp-qa-collab` line the collaborator sent, then run the command below.
- If you received it as a file, drop the leading `pbpaste |` and add `< received-file.pub` at the end.
- A private key, or anything that is not a public key, is rejected.

```bash
pbpaste | ssh -i ~/.ssh/hsp-qa-vm_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=~/.ssh/hsp-qa-vm_known_hosts ubuntu@<FIXED_IP> 'sudo hsp-qa-add-collab'
```

`registered: 256 SHA256:… hsp-qa-collab (ED25519)` means the key is registered. Then send message ③.

### ③ Message to send after registering

```text
[HSP QA fixed-IP proxy] Step 2: turn on the proxy

Your public key is registered. Please follow these steps.

1) Turn on the proxy
ssh -f -N -M -S ~/.ssh/hsp-qa-collab.ctl -D 127.0.0.1:1080 -i ~/.ssh/hsp-qa-collab_ed25519 -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 collab@<FIXED_IP>
- The first time, it asks "Are you sure you want to continue connecting (yes/no/[fingerprint])?". Instead of yes, paste the server fingerprint below and press Enter. It connects only if the fingerprint matches.
<HOST_KEY_FINGERPRINT>
- If the same question shows up again, the fingerprint is different. Type no and let me know.
- If you're back at the prompt with no message, it worked. It keeps running in the background.

2) Check that traffic leaves through the fixed IP
curl --noproxy "" --proxy socks5h://127.0.0.1:1080 'https://api.ipify.org?format=json'
→ {"ip":"<FIXED_IP>"} means it works.

3) Set the proxy when you call HSP QA
Proxy address: socks5h://127.0.0.1:1080
- curl: add --proxy socks5h://127.0.0.1:1080
- Python: install httpx[socks] or requests[socks] and set the address above as the proxy
- Our repository: HSP_PROXY_URL=socks5h://127.0.0.1:1080 (already the default of scripts/_env.sh)
Only requests that set the proxy go out through the fixed IP. Your browser and other apps keep their normal connection.

4) Check that it's on → "Master running" means it's on
ssh -S ~/.ssh/hsp-qa-collab.ctl -O check collab@<FIXED_IP>

5) Turn it off
ssh -S ~/.ssh/hsp-qa-collab.ctl -O exit collab@<FIXED_IP>

If something goes wrong
- No response after sleep or a Wi-Fi change: turn it off with 5), then run 1) again.
- "Address already in use": it's already on, or another program is using port 1080. Check with 4) first; if it's another program, change 1080 to another number such as 1081 in both the command and the proxy address.
- "Permission denied (publickey)": your key isn't registered yet. Let me know.
- HSP QA returns 403: the IP allow-listing on the HSP side isn't done yet. If the IP check in 2) is right, your setup is fine.
- This account is proxy-only, so you can't open a shell on the server.
```

### ④ Auto-reconnect (send when a tunnel drops)

The tunnel is one long-lived SSH connection. Sleep, a Wi-Fi change or a reset connection ends it, and nothing starts it again. On 2026-12-01 the collaborator's tunnel ended this way at 12:09 KST while the server stayed healthy, and no reconnection reached the server afterwards.

The block below makes macOS (launchd) keep the tunnel up instead. The collaborator pastes it into Terminal once.
- It replaces the manual start command in ③. The proxy address stays `socks5h://127.0.0.1:1080`.
- It stops the old manual tunnel first, so port 1080 is free.
- It reconnects about 10 seconds after any drop, and starts at login.
- It pins the server host key in `~/.ssh/hsp-qa-known_hosts`, so it never waits at a fingerprint prompt.
- Tested on 2026-12-01 with a temporary collaborator key:
  - It connected in 2 seconds.
  - It reconnected about 10 seconds after a killed client and after a server-side disconnect.
  - Pasting the block a second time also worked.

```bash
ssh -S ~/.ssh/hsp-qa-collab.ctl -O exit collab@<FIXED_IP> 2>/dev/null
lsof -a -t -iTCP:1080 -sTCP:LISTEN -c ssh | xargs kill 2>/dev/null
echo '<FIXED_IP> ssh-ed25519 <HOST_PUBLIC_KEY>' > ~/.ssh/hsp-qa-known_hosts
mkdir -p ~/Library/LaunchAgents ~/Library/Logs
cat > ~/Library/LaunchAgents/com.hsp-qa.tunnel.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>com.hsp-qa.tunnel</string>
<key>ProgramArguments</key><array>
<string>/usr/bin/ssh</string><string>-N</string>
<string>-D</string><string>127.0.0.1:1080</string>
<string>-i</string><string>$HOME/.ssh/hsp-qa-collab_ed25519</string>
<string>-o</string><string>UserKnownHostsFile=$HOME/.ssh/hsp-qa-known_hosts</string>
<string>-o</string><string>IdentitiesOnly=yes</string>
<string>-o</string><string>BatchMode=yes</string>
<string>-o</string><string>ExitOnForwardFailure=yes</string>
<string>-o</string><string>ServerAliveInterval=15</string>
<string>-o</string><string>ServerAliveCountMax=3</string>
<string>-o</string><string>ConnectTimeout=15</string>
<string>collab@<FIXED_IP></string>
</array>
<key>RunAtLoad</key><true/>
<key>KeepAlive</key><true/>
<key>ThrottleInterval</key><integer>10</integer>
<key>StandardErrorPath</key><string>$HOME/Library/Logs/hsp-qa-tunnel.log</string>
</dict></plist>
EOF
launchctl bootout gui/$(id -u)/com.hsp-qa.tunnel 2>/dev/null
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.hsp-qa.tunnel.plist
```

Check after about 10 seconds. `{"ip":"<FIXED_IP>"}` means it works.

```bash
curl --noproxy "" --proxy socks5h://127.0.0.1:1080 'https://api.ipify.org?format=json'
```

- Stop: `launchctl bootout gui/$(id -u)/com.hsp-qa.tunnel`
- Start again: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.hsp-qa.tunnel.plist`
- Remove: stop it, then `rm ~/Library/LaunchAgents/com.hsp-qa.tunnel.plist ~/.ssh/hsp-qa-known_hosts`
- Errors go to `~/Library/Logs/hsp-qa-tunnel.log` (read it with `tail -5`):
  - `Operation timed out`: the current network blocks outbound port 22 (company, school or public Wi-Fi). The server would need a second SSH port such as 443.
  - `Permission denied (publickey)`: the key is not registered, or it has a passphrase (launchd cannot answer a prompt).

Revoking collaborator access:

```bash
ssh -i ~/.ssh/hsp-qa-vm_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=~/.ssh/hsp-qa-vm_known_hosts ubuntu@<FIXED_IP> 'sudo truncate -s 0 /home/collab/.ssh/authorized_keys'
```

## Caveats

- **Idle reclamation**: Oracle may reclaim an Always Free VM whose CPU (95th percentile) and network utilization both stay under 20% for 7 days. A VM used only as a proxy easily meets that condition.
  - If the tunnel won't open, check the state of `hsp-qa-vm` in the console.
  - If it is stopped, press Start.
  - If it is gone, create it again with the same shape and reattach `hsp-qa-ip`.
  - The reserved IP is kept apart from the VM, so the address registered with HSP does not change.
- Showing the fixed IP and being allowed by HSP are two different things.
  - Until the IP is allowed, HSP QA returns a Cloudflare 403 even through the proxy.
  - Check whether it is allowed with the `initialize` line from `scripts/hsp-check.py --proxy …`: PASS means HSP answered through the proxy.

## Teardown (when QA ends)

1. Ask HashKey to remove <FIXED_IP> from the allow list and confirm it is gone. **Do this before deleting the reserved IP**: a deleted IP can be reassigned to another Oracle customer.
2. You and each collaborator stop your own proxies (`-O exit`). A collaborator who used the auto-reconnect setup in ④ runs its Stop and Remove commands instead; otherwise launchd keeps reconnecting every 10 seconds.
3. Oracle console → Compute → Instances → `hsp-qa-vm` → Actions → Terminate. Check "Permanently delete the attached boot volume" to delete the boot disk too.
4. Networking → IP management → Reserved public IPs → `hsp-qa-ip` → Delete.
5. (Recommended) Networking → Virtual cloud networks → `hsp-qa-vcn` → Delete. This also deletes the subnet, internet gateway, route table and security list.
6. Confirm that all of these lists are empty:
   - Instances (a Terminated entry is fine)
   - Block Storage → Boot volumes
   - Reserved public IPs
   - VCN
7. On the Mac, delete `~/.ssh/hsp-qa-vm_ed25519`, `~/.ssh/hsp-qa-vm_ed25519.pub` and `~/.ssh/hsp-qa-vm_known_hosts`, and set `HSP_PROXY_URL=` (empty) in `.env` (the dev scripts otherwise default to the tunnel). Collaborators also delete their keys and the server's host entry (`rm ~/.ssh/hsp-qa-collab_ed25519 ~/.ssh/hsp-qa-collab_ed25519.pub && ssh-keygen -R <FIXED_IP>`).
