# Install on a cloud VM with Ansible

> **Status.** On Hetzner Cloud, this guide has been run start to finish against release 0.1.3:
> creating the VM, installing the server, DNS and Let's Encrypt, signing in `rt`, enrolling a
> machine, the agent, browser and terminal attach, and teardown. Teardown removed the server,
> firewall and SSH key, a second run changed nothing, and it refused to run without the name
> confirmation. The AWS, Google Cloud, Azure and DigitalOcean playbooks have not yet been run
> against real accounts: read what they create before you use them, and expect to adjust provider
> settings such as machine types and image names.

Follow this page top to bottom and you end with a terminal on one of your machines, open in a
browser or in your own terminal, through your own Rootkeel server on a cloud VM. It takes about 45
minutes, and the VM costs a few cents per hour.

The Ansible content in [`deploy/ansible`](../deploy/ansible) creates the VM and installs the server
on it the same way as [install.md](install.md): it does steps 3 to 8 there (firewall, release
checkout, TLS certificate, settings file, `scripts/prepare.sh`, `scripts/compose.sh`). This page
then walks through the rest, from the client and the machine to share. install.md stays the full
reference for every step.

The guide is split by side. Each side is a different computer; your workstation and your client
computer can be the same one.

| Side | Computer | What you do there |
|---|---|---|
| **Server side** | Your workstation, which runs Ansible; Ansible creates the cloud VM that becomes the server | Create the VM and install the server, then add three DNS records |
| **Client side** | Your own computer (Linux, macOS, or WSL on Windows) | Install `rt`, sign in as owner, create a machine credential, and later open terminals |
| **Enrolled machine side** | The Linux machine whose terminal you want to reach (Debian 13 or Ubuntu 24.04) | Install the agent with the machine credential |

The order is: server side, then client side, then enrolled machine side, then back to the client
side to open the terminal. Every command block says which side it runs on. Set your values once in
step 0, and every later block pastes as it is.

### Testing next to a Rootkeel you already use

A machine can belong to only one Rootkeel. The agent installs under fixed system-wide names: the
`rootkeel-agent` and `rootkeel-terminal` services, the `rt-agent` user, `/opt/rootkeel` and
`/var/lib/rootkeel/machine.json`. Running Part 3 on a machine already enrolled with another
Rootkeel replaces that enrollment and ends its sessions.

To test without touching a setup you rely on:

1. Use a fresh machine (a spare server or a small VM) and do Part 2 **and** Part 3 on it. It is
   then both "your computer" and the enrolled machine, as the note at the end of 2.3 describes.
2. Never run Part 3 on a machine that is already enrolled elsewhere.
3. `rt` keeps one sign-in per server (`~/.config/rt/<server>/credential`), so signing in to the
   test server does not remove another. But the last `rt login` becomes the default server for
   every `rt` command. On a computer you also use with another Rootkeel, add
   `--url https://$RK_HOST` to every `rt` command, or keep the test on the fresh machine.
4. For the last step, either SSH to the fresh machine and run `rt attach main --machine devbox`
   there, or open the `rt grant` link (4.1) in a browser on any computer. A browser grant changes
   nothing on the computer you open it on.

## Step 0: Before you start

You need these four things. Collect them first so nothing stops you halfway.

| You need | Example | Notes |
|---|---|---|
| A cloud account and an API credential for it | A Hetzner Cloud API token (Read & Write) | Use a project of its own, so nothing else lives next to the VM |
| A domain where you can add DNS records | `example.com` | You add three A records during step 1.3 |
| An email address | `you@example.com` | Let's Encrypt sends certificate expiry notices there |
| A Linux account to share on the enrolled machine | `alice` | An ordinary account, not root |

The server answers on three names. Pick a base name and the other two follow from it:

| Name | Example | Used for |
|---|---|---|
| Base name | `term.example.com` | The server's main address (`RT_PUBLIC_HOST`) |
| Owner name | `owner.term.example.com` | Browser terminals; always `owner.` followed by the base name |
| Relay name | `term-relay.example.com` | The tunnel the enrolled machine dials (`RT_RELAY_HOST`) |

On **each** of the three computers, open a terminal and set your values. Run this again in every
new terminal window:

```sh
export RK_HOST=term.example.com          # base name
export RK_RELAY=term-relay.example.com   # relay name
export RK_EMAIL=you@example.com          # for Let's Encrypt
export RK_VERSION=0.1.3                  # the Rootkeel release
```

## Part 1: Server side

Everything in this part runs **on your workstation**. At the end, the server answers on
`https://$RK_HOST` and you hold its owner credential.

### 1.1 Install Ansible and get the playbooks

On Debian or Ubuntu, first `sudo apt-get install -y git python3-venv`. Then:

```sh
# on your workstation
python3 -m venv ~/rk-ansible
~/rk-ansible/bin/pip install "ansible-core>=2.19" requests python-dateutil
export PATH="$HOME/rk-ansible/bin:$PATH"
ansible --version | head -1          # expect: ansible [core 2.19...] or later

git clone https://github.com/rootkeel/rootkeel.git ~/rootkeel
cd ~/rootkeel/deploy/ansible
ansible-galaxy collection install -r requirements.yml
```

`requests python-dateutil` are the libraries Hetzner Cloud needs. For another provider, install
its libraries instead, from the table in 1.2.

### 1.2 Give Ansible your cloud credential and an SSH key

```sh
# on your workstation
ls ~/.ssh/id_ed25519.pub || ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519
export HCLOUD_TOKEN=paste-your-hetzner-token-here
```

The key lets Ansible log in to the new VM; set `rootkeel_ssh_public_key_file` to use another one.
The playbooks never take credentials as settings: each provider's collection reads them from its
usual environment variables or files.

| Provider | `rootkeel_cloud` | Python libraries | Credential |
|---|---|---|---|
| Hetzner Cloud | `hetzner` | `requests python-dateutil` | `HCLOUD_TOKEN` |
| DigitalOcean | `digitalocean` | `pydo azure-core` | `DIGITALOCEAN_TOKEN` |
| AWS | `aws` | `boto3 botocore` | `AWS_PROFILE`, or `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`; `AWS_REGION` for the region. Or `~/.aws/credentials`. |
| Google Cloud | `gcp` | `google-auth requests` | `GCP_PROJECT`, plus `gcloud auth application-default login` (or `GCP_AUTH_KIND=serviceaccount` with `GCP_SERVICE_ACCOUNT_FILE`) |
| Azure | `azure` | The collection's `requirements.txt` (under `ansible_collections/azure/azcollection/`) | `az login`, or `AZURE_SUBSCRIPTION_ID`, `AZURE_CLIENT_ID`, `AZURE_SECRET` and `AZURE_TENANT` |

### 1.3 Create the VM and install the server

```sh
# on your workstation, in ~/rootkeel/deploy/ansible
ansible-playbook site.yml -e rootkeel_cloud=hetzner \
  -e rootkeel_public_host=$RK_HOST -e rootkeel_relay_host=$RK_RELAY \
  -e rootkeel_letsencrypt_email=$RK_EMAIL
```

For another provider, change `rootkeel_cloud`, and pick a region if the default does not suit you,
for example `-e rootkeel_gcp_zone=europe-west3-a`, `-e rootkeel_azure_location=westeurope` or
`-e rootkeel_digitalocean_region=fra1` ([Settings](#settings) lists them all).

A new VM gets a new address, so the DNS records cannot exist before it does. After a minute or two
the run stops and prints the VM's address, for example:

```
"Create these A records, each pointing at 203.0.113.10, if they do not exist yet:",
"term.example.com",
"owner.term.example.com",
"term-relay.example.com",
```

**Leave it running.** At your DNS provider, create those three A records pointing at that address,
as in [install.md step 2](install.md#2-create-the-dns-records). If your DNS provider can proxy
traffic (Cloudflare's orange cloud, for example), set each record to DNS only. The run asks each
zone's own nameservers directly, so it notices the records within a minute or so even if a resolver
cached the names earlier. It then gets the certificate, installs certbot's renewal hook, starts the
server and ends with:

```
Rootkeel v0.1.3 answers on https://term.example.com:443/
```

If it gives up waiting (`rootkeel_dns_wait_seconds`, 15 minutes per record by default), create the
records and run the same command again. Every step is safe to repeat, and the provider modules
find the VM that already exists.

### 1.4 Check the server and copy the owner credential

```sh
# on your workstation
curl -sS -o /dev/null -w '%{http_code}\n' https://$RK_HOST/     # expect: 200
ssh root@203.0.113.10 cat /srv/rootkeel/prod/owner             # use the address from 1.3
```

The second command prints the **owner credential**: one line of 64 hex characters. Whoever holds
it controls the server, so keep it private. You paste it in step 2.2.

The login user is `root` on Hetzner Cloud and DigitalOcean, `admin` on AWS, and `rootkeel` on
Google Cloud and Azure. On those three, use `sudo cat` instead of `cat`. (A Google Cloud project
that enforces OS Login ignores the SSH key the playbook adds, so the install cannot log in there.)
[install.md step 8](install.md#check-that-it-is-healthy) has more checks.

## Part 2: Client side

Everything in this part runs **on your computer**. At the end, `rt` is signed in to your server
and you hold `machine.json`, the credential for the machine you will share.

### 2.1 Install rt

Pick your platform: `linux-x86_64`, `linux-arm64`, `macos-arm64` (Apple silicon) or
`macos-x86_64`. `uname -sm` tells you which.

```sh
# on your computer
PLATFORM=linux-x86_64
mkdir -p ~/rootkeel-download ~/.local/bin && cd ~/rootkeel-download
curl -fLO "https://github.com/rootkeel/rootkeel/releases/download/v$RK_VERSION/rt-$RK_VERSION-$PLATFORM.tar.gz"
curl -fLO "https://github.com/rootkeel/rootkeel/releases/download/v$RK_VERSION/SHA256SUMS"
grep " rt-$RK_VERSION-$PLATFORM.tar.gz\$" SHA256SUMS | sha256sum -c -    # macOS: shasum -a 256 -c -
tar -xzf "rt-$RK_VERSION-$PLATFORM.tar.gz"
install -m 755 "rt-$RK_VERSION-$PLATFORM/rt" ~/.local/bin/rt
export PATH="$HOME/.local/bin:$PATH"
rt --help | head -1
```

The check prints `rt-0.1.3-linux-x86_64.tar.gz: OK`; stop if it prints `FAILED`. The last line
prints `usage: rt [-h] [--url URL] ...`. To keep `rt` on your path in new windows, add the
`export PATH` line to `~/.bashrc` (Linux) or `~/.zshrc` (macOS).

### 2.2 Sign in as owner

```sh
# on your computer
rt login --owner-credential --url https://$RK_HOST
```

At the prompt, paste the owner credential from step 1.4 and press Enter. Nothing shows while you
paste. Expected:

```
Signed in to term.example.com. The owner credential is in ~/.config/rt/term.example.com/credential, readable only by you.
No machine is enrolled yet. Next: rt enrollment, then rt enroll on the machine to share.
```

### 2.3 Create the machine credential

Pick a short name for the machine you will share, for example `devbox`. Then run both commands
**within five minutes**:

```sh
# on your computer
rt enrollment --name devbox     # prints a one-use enrollment code
rt enroll ~/machine.json        # paste that code at the prompt
```

Expected from the second command:

```
Machine credential for devbox in environment prod saved; its agent dials term-relay.example.com:443 only. ...
```

`machine.json` is the machine's own password. Copy it over a private channel to the home folder
of the account you will use on the machine to share in Part 3, the one that can use `sudo` (here
`you`, not `alice`), then delete your copy:

```sh
# on your computer
scp ~/machine.json you@devbox:
rm ~/machine.json
```

If your computer **is** the machine to share, skip the copy and keep the file where it is.

## Part 3: Enrolled machine side

Everything in this part runs **on the machine to share**, as a user who can use `sudo`. At the end,
the machine is connected to your server and its terminal session `main` is running.

### 3.1 Create the account to share (if it does not exist)

```sh
# on the machine to share
sudo adduser --disabled-password --gecos "" alice
```

Share an ordinary account, not root. Anyone holding the owner credential or a session link gets
this account's shell ([Sharing root](install.md#sharing-root) explains the exception).

### 3.2 Download and check the agent

```sh
# on the machine to share
mkdir -p ~/rootkeel-download && cd ~/rootkeel-download
curl -fLO "https://github.com/rootkeel/rootkeel/releases/download/v$RK_VERSION/rootkeel-agent-$RK_VERSION-linux.tar.gz"
curl -fLO "https://github.com/rootkeel/rootkeel/releases/download/v$RK_VERSION/SHA256SUMS"
grep " rootkeel-agent-$RK_VERSION-linux.tar.gz\$" SHA256SUMS | sha256sum -c -
tar -xzf "rootkeel-agent-$RK_VERSION-linux.tar.gz"
```

The check prints `rootkeel-agent-0.1.3-linux.tar.gz: OK`.

### 3.3 Install the agent

Point the installer at the account to share and at `machine.json` (in the home folder of the
`sudo` account you are logged in as, where step 2.3 copied it):

```sh
# on the machine to share
cd ~/rootkeel-download/rootkeel-agent-$RK_VERSION
sudo agent/install.sh alice ~/machine.json
```

It installs Zellij, the tunnel and `rt`, and starts two services. Its last line is:

```
Agent installed for alice; enrolled with prod via term-relay.example.com:443; session main; loopback ports 8082/8083.
```

### 3.4 Check and tidy up

```sh
# on the machine to share
systemctl is-active rootkeel-terminal rootkeel-agent     # expect: active, twice
sudo rm -f ~/machine.json && rm -rf ~/rootkeel-download
```

The installer keeps its own protected copy of the credential, so the original can go.

Back **on your computer**, `rt machines` now lists the machine as `enabled`.

## Part 4: Client side again: open the terminal

Back **on your computer**. You can open the shared machine's terminal in a browser or in your own
terminal.

### 4.1 In a browser

```sh
# on your computer
rt grant main --machine devbox
```

It prints one line of JSON. Open its `url` (`https://owner.term.example.com/g/g_.../main`) in any
browser, on any device, and paste its `token` into the "Sign in to the terminal" form. You are now
in alice's shell on the machine.

On a phone, run `rt grant main --machine devbox --qr` instead and scan the code with the camera:
the terminal opens already signed in.

The browser stays signed in until you end the grant. `rt grants` lists open grants and
`rt revoke g_...` ends one.

### 4.2 In your own terminal

This needs Zellij 0.45.1 on your computer (exactly that version). On Linux x86-64:

```sh
# on your computer
curl -fL https://github.com/zellij-org/zellij/releases/download/v0.45.1/zellij-x86_64-unknown-linux-musl.tar.gz | tar -xz -C ~/.local/bin
zellij --version      # expect: zellij 0.45.1
rt attach main --machine devbox
```

On other platforms, take the matching file from the
[Zellij 0.45.1 release](https://github.com/zellij-org/zellij/releases/tag/v0.45.1). If your
computer is also the shared machine, the agent installer already put Zellij in `/usr/local/bin`.

`rt attach` reconnects by itself when the network drops. To detach and leave the session running,
press `Ctrl+Alt+g`, then `d`. With only one machine enrolled you can leave out `--machine devbox`.

**You are done.** The server, the client and the enrolled machine all work. The rest of the page
is reference: what the playbooks contain, their settings, cleaning up and fixing problems.

## What is in deploy/ansible

| File | What it does |
|---|---|
| `site.yml` | Runs `provision.yml`, then `install.yml`: one command from nothing to a running server. |
| `provision.yml` | Creates the VM and its firewall on one provider (role `rootkeel_cloud_vm`). |
| `install.yml` | Installs the server on the VM just created (role `rootkeel_server`). |
| `teardown.yml` | Deletes the VM, all its data and everything `provision.yml` created for it. |
| `requirements.yml` | The providers' Ansible collections, pinned. |

Each provider gets the same thing: a firewall that lets in TCP 22 (SSH), `rootkeel_public_port`
(TCP 443) and, for certbot, TCP 80; an SSH key from your workstation; and one Debian 13 VM with a
public IPv4 address. Everything is named after `rootkeel_vm_name` (default `rootkeel`). On Hetzner
Cloud and DigitalOcean, a key already in the project or account is used as it is, under its own
name, and teardown leaves it there.

| Provider | `rootkeel_cloud` | Collection | Default size and place | Created | Run against a real account |
|---|---|---|---|---|---|
| Hetzner Cloud | `hetzner` | `hetzner.hcloud` | `cx23` in `nbg1` | SSH key, firewall, server | Yes, start to finish |
| DigitalOcean | `digitalocean` | `digitalocean.cloud` | `s-1vcpu-2gb` in `nyc3` | SSH key, cloud firewall, Droplet | Not yet |
| AWS | `aws` | `amazon.aws` | `t3.small` in `AWS_REGION` (or `us-east-1`) | Key pair, security group in the default VPC, instance | Not yet |
| Google Cloud | `gcp` | `google.cloud` | `e2-small` in `us-central1-a` | Two firewall rules on the default network, instance | Not yet |
| Azure | `azure` | `azure.azcollection` | `Standard_B2s` in `eastus` | A resource group holding the network, address, security group and VM | Not yet |

## Settings

Pass settings with `-e name=value`, or put them in a YAML file and pass `-e @settings.yml`.

| Setting | Default | Meaning |
|---|---|---|
| `rootkeel_cloud` | (required) | `aws`, `gcp`, `azure`, `hetzner` or `digitalocean`. |
| `rootkeel_public_host` | (required) | `RT_PUBLIC_HOST`, for example `term.example.com`. |
| `rootkeel_relay_host` | (required) | `RT_RELAY_HOST`, for example `term-relay.example.com`. |
| `rootkeel_tls_mode` | `letsencrypt` | `letsencrypt` (certbot, as in install.md step 5 option A), `files` (a certificate you have, option B) or `lab-ca` (a throwaway CA, for private trials only). |
| `rootkeel_letsencrypt_email` | (required for `letsencrypt`) | The address Let's Encrypt sends expiry notices to. |
| `rootkeel_tls_cert_src`, `rootkeel_tls_key_src` | (required for `files`) | Paths on your workstation to the full chain and the unencrypted key. |
| `rootkeel_version` | `v0.1.3` | The release tag to install. |
| `rootkeel_vm_name` | `rootkeel` | The VM's name; its other resources are named after it. |
| `rootkeel_ssh_source_cidrs` | `[0.0.0.0/0]` | Who may reach SSH. Narrow it to your own address where you can. |
| `rootkeel_ssh_public_key_file` | `~/.ssh/id_ed25519.pub` | The key installed on the VM. Set `rootkeel_ssh_private_key_file` too if ssh does not find the private key by itself. |
| `rootkeel_dns_wait_seconds` | `900` | With `letsencrypt`, how long to wait for each DNS record to point at the VM on its zone's nameservers. |
| `rootkeel_public_ip` | The address Ansible connects to | The address the DNS records must point at. Set it to the public IPv4 address when Ansible reaches the host by hostname or through NAT. |

The other server settings (`rootkeel_environment`, `rootkeel_public_port`, `rootkeel_https_bind`,
`rootkeel_state_dir`, `rootkeel_hsts_max_age`) default to the values in install.md step 6 and are
listed with comments in
[`roles/rootkeel_server/defaults/main.yml`](../deploy/ansible/roles/rootkeel_server/defaults/main.yml).
The provider settings (region, zone, location, machine type, image, resource group) are in
[`roles/rootkeel_cloud_vm/defaults/main.yml`](../deploy/ansible/roles/rootkeel_cloud_vm/defaults/main.yml).

### Running it again and upgrading

Running the same command again changes nothing on a working server. The settings file is created
once from the release's `server/example.env`; later runs only rewrite the settings listed above,
so any other edit you make to `/etc/rootkeel/rootkeel.env` stays.

That also means a new `rootkeel_version` checks out the new release but keeps the image pins
already in the settings file. To upgrade, follow [Upgrade](install.md#upgrade) in install.md.

## Cleaning up

Do this in order: client side first, then the enrolled machine, then the server.

**Client side**, on your computer:

```sh
rt machine-revoke devbox --url https://$RK_HOST   # disables the machine's credential and ends its grants
rt logout --url https://$RK_HOST                  # removes only this server's sign-in
```

`--url` makes sure these act on this server, not on whichever server you signed in to last.
Signing out keeps the owner credential valid; deleting the server (below) is what ends it. Remove
`rt` itself (`rm ~/.local/bin/rt`) only if you use it with no other Rootkeel. Never
`rm -rf ~/.config/rt`: that deletes the sign-ins to every server.

**Enrolled machine side**, on the shared machine:

```sh
sudo systemctl disable --now rootkeel-agent rootkeel-terminal
sudo systemctl kill --kill-whom=all --signal=SIGKILL rootkeel-terminal   # ends the terminal session
sudo rm -rf /var/lib/rootkeel /var/lib/rootkeel-helper /opt/rootkeel /etc/systemd/system/rootkeel-*.service /etc/sysctl.d/60-rootkeel.conf
sudo systemctl daemon-reload
sudo rm -f /usr/local/bin/zellij /usr/local/bin/frpc /usr/local/bin/rt
sudo userdel rt-agent
```

The second line matters: the terminal service stops with `KillMode=process`, which leaves its
Zellij session running on purpose so the session survives restarts. Without that line the session
keeps running as alice until a reboot.

**Server side**, on your workstation, in `~/rootkeel/deploy/ansible`. `teardown.yml` deletes the VM
and everything on it, including the owner credential and the database, for good; back up first if
you may want them again ([Back up](install.md#back-up)). Pass the same provider settings (region,
zone, location, resource group, VM name) as when you created it, and repeat the VM's name
(`rootkeel` unless you set `rootkeel_vm_name`) to confirm:

```sh
ansible-playbook teardown.yml -e rootkeel_cloud=hetzner -e rootkeel_teardown_confirm=rootkeel
```

For the other providers:

```sh
ansible-playbook teardown.yml -e rootkeel_cloud=digitalocean -e rootkeel_digitalocean_region=fra1 -e rootkeel_teardown_confirm=rootkeel
ansible-playbook teardown.yml -e rootkeel_cloud=aws -e rootkeel_teardown_confirm=rootkeel
ansible-playbook teardown.yml -e rootkeel_cloud=gcp -e rootkeel_gcp_zone=europe-west3-a -e rootkeel_teardown_confirm=rootkeel
ansible-playbook teardown.yml -e rootkeel_cloud=azure -e rootkeel_teardown_confirm=rootkeel
```

On Hetzner Cloud, teardown removes the server, the firewall and the SSH key it uploaded; running it
again changes nothing, and it refuses to run without the confirmation. Teardown has not been run
against real AWS, Google Cloud, Azure or DigitalOcean accounts. On Azure it deletes the whole
resource group (`rootkeel-rg` by default), so do not put anything else in it.

Then delete the three DNS records.

## Troubleshooting

| Side | Symptom | Fix |
|---|---|---|
| Server | Run times out waiting for DNS | Check the three records exist, point at the printed address, and are not proxied by your DNS provider. Run the same command again |
| Server | `curl` to `https://$RK_HOST/` times out | The provider's firewall must allow TCP 443 and 80; the playbook creates that rule, so check the VM is running |
| Client | `install: invalid target '~/.local/bin/rt'` | The folder is missing: `mkdir -p ~/.local/bin`, then repeat the `install` line |
| Client | `rt: command not found` | `export PATH="$HOME/.local/bin:$PATH"` |
| Client | `rt login refused (401): Owner credential required` | The pasted value is wrong or cut short. Copy it again (step 1.4) and check `--url` |
| Client | `rt refused (401): Enrollment code invalid or consumed` | Codes last five minutes and work once. Run `rt enrollment` again |
| Client | `rt enrollment refused (409): An enrolled machine is already named devbox` | Pick another name, or `rt machine-revoke devbox` first |
| Client | `rt grant refused (503): Machine unavailable`, or `rt attach` keeps retrying | The enrolled machine is not connected; see the next row |
| Enrolled machine | Services not `active` | `journalctl -u rootkeel-agent -n 50` shows why. `curl -sS -o /dev/null -w '%{http_code}\n' https://$RK_RELAY/` must print `404`, which means the server answered |
| Enrolled machine | Installer refuses to share `root` | Share an ordinary account. Root only with `--allow-root`, and only if you accept the risk |
| Browser | `Grant invalid or ended. Request a new session.` | The token is wrong or the grant was revoked. Run `rt grant main` again |

On the server, the full logs are in `/opt/rootkeel-server`:
`sudo scripts/compose.sh /etc/rootkeel/rootkeel.env logs --tail 100`.
[Troubleshooting](install.md#troubleshooting) in install.md covers more cases.
