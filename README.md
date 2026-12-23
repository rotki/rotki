<div id="top"></div>

<p align="center">
  <img src="https://raw.githubusercontent.com/rotki/rotki/develop/frontend/app/public/assets/images/rotkehlchen_no_text.png" alt="rotki Logo" width="250">
</p>

<h1 align="center">rotki: The Opensource, Self-Hosted Portfolio Manager</h1>

<p align="center">
  <strong>A privacy-focused portfolio manager, accounting, and analytics tool.</strong>
</p>

<div align="center">

[![GitHub release](https://img.shields.io/github/release/rotki/rotki.svg)](https://GitHub.com/rotki/rotki/releases/)
[![Docker Image Version](https://img.shields.io/docker/v/rotki/rotki/latest?label=Docker)](https://hub.docker.com/r/rotki/rotki)
[![GitHub commits](https://img.shields.io/github/commits-since/rotki/rotki/latest.svg)](https://GitHub.com/rotki/rotki/commit/)
[![GitHub contributors](https://img.shields.io/github/contributors/rotki/rotki.svg?style=flat)](https://github.com/rotki/rotki/graphs/contributors)
[![Visitors](https://api.visitorbadge.io/api/visitors?path=rotki%2Frotki%20&countColor=%23263759&style=flat)](https://rotki.com/)
[![GitHub forks](https://img.shields.io/github/forks/rotki/rotki)](https://github.com/rotki/rotki/forks)
[![GitHub stars](https://img.shields.io/github/stars/rotki/rotki)](https://github.com/rotki/rotki/stargazers)
[![GitHub last commit](https://img.shields.io/github/last-commit/rotki/rotki)](https://github.com/rotki/rotki/commits/master)
[![Github downloads](https://img.shields.io/github/downloads/rotki/rotki/total.svg)](https://GitHub.com/rotki/rotki/releases/)
[![Hiring](https://img.shields.io/badge/Hiring-Open-brightgreen)](https://rotki.com/jobs/)
[![X Follow](https://img.shields.io/twitter/follow/rotkiapp)](https://x.com/rotkiapp)
[![Discord](https://img.shields.io/discord/657906918408585217.svg?label=&logo=discord&logoColor=ffffff&color=7389D8&labelColor=6A7EC2)](https://discord.rotki.com/)

</div>

---

## 📌 **Table of Contents**
- [📖 Overview](#overview)
- [✨ Features](#features)
- [🚀 Installation](#installation)
- [🤖 Use rotki with AI assistants](#use-rotki-with-ai-assistants)
- [🛠️ Build on rotki](#build-on-rotki)
- [📘 Usage](#usage)
- [📜 Changelog](#changelog)
- [🤝 Contribute](#contribute)
- [📢 Get in Touch](#get-in-touch)
- [💰 Donations](#donations)
- [📄 License](#license)

---

<div id="overview"></div>

## 📖 **Overview**
[rotki](https://rotki.com/) is an opensource self-hosted portfolio management tool that puts privacy first. Unlike most competitors, which are closed-source SaaS platforms requiring you to hand over sensitive financial data, rotki keeps your data encrypted and stored locally ensuring you stay in control. Our mission is to bring transparency to the crypto and financial sectors through opensource software, empowering users with a secure, self-sovereign alternative to cloud-based tracking services.

🔹 **Why choose rotki?**
- **Open-source & Transparent** 📖  
- **Self-hosted** 🏠  
- **Privacy-Focused** 🔒  
- **Multi-Platform Support** 🖥  
- **Powerful Analytics & Reporting** 📊  

For **advanced features**, check out the [Pro Version](https://rotki.com/products/) or explore the [Integrations Page](https://rotki.com/integrations).

---

<div id="features"></div>

## ✨ **Features**
✅ **Portfolio Overview**: Track balances across multiple platforms, blockchains, and exchanges.  
✅ **Graphical Insights**: Historical data visualization for better financial decision-making.  
✅ **Transaction Decoding**: Readable breakdown of blockchain transactions, exchange events and other history.  
✅ **Data Customization**: Personalize UI, main currency, language, and more.  
✅ **PnL Reports**: Perform detailed profit/loss analysis using customizable accounting settings.  
✅ **MCP Server**: Give compatible AI assistants privacy-filtered access to your local financial data.

---

<div id="installation"></div>

## 🚀 **Installation**
rotki supports **Windows, macOS, and Linux**.

📌 **Recommended Installation Method**:
- [Download Pre-Packaged Binaries](https://docs.rotki.com/requirement-and-installation/packaged-binaries.html)

### Run with Docker

Start rotki at <http://localhost:8080> with one command:

```bash
docker run -p 8080:80 \
  -v ~/.rotki/data:/data \
  -v ~/.rotki/logs:/logs \
  rotki/rotki
```

See the [Docker image guide](packaging/docker/README.md) for authentication, configuration and hardened deployments.

### Advanced installation

#### Building from source

Building rotki requires Node.js 22+, pnpm 10+, Python 3.14t, uv and the stable Rust toolchain. Docker is only needed if you want to build or run the container image.

Follow the [build-from-source guide](https://docs.rotki.com/requirement-and-installation/build-from-source.html).

---

<div id="use-rotki-with-ai-assistants"></div>

## 🤖 **Use rotki with AI assistants**

rotki's local MCP server lets compatible AI assistants analyze your balances and history, look up asset details and cached prices, and understand rotki's event taxonomy. It can also investigate accounting issues and preview transaction re-decoding and bridge links. Applying a preview requires your approval in a compatible client. Your privacy level controls which identifiers reach the assistant. Follow the [MCP setup guide](https://docs.rotki.com/usage-guides/mcp.html?utm_source=github&utm_medium=readme&utm_campaign=build_on_rotki) to connect an assistant.

MCP tools require a **Basic plan or higher**. See the [available plans](https://rotki.com/products/?utm_source=github&utm_medium=readme&utm_campaign=build_on_rotki) for details.

---

<div id="build-on-rotki"></div>

## 🛠️ **Build on rotki**

Use rotki as the local data layer for your own finance tooling:

- **MCP** at `/mcp` gives AI agents a privacy-filtered interface to rotki data.
- **REST API** at `/api/1` gives scripts and applications JSON access to the backend. See the [API reference](docs/api.rst).
- **AI-readable docs** are published as [`llms.txt`](https://docs.rotki.com/llms.txt?utm_source=github&utm_medium=readme&utm_campaign=build_on_rotki).

MCP tools require a **Basic plan or higher**. REST API endpoints follow rotki's normal feature and plan limits.

---

<div id="usage"></div>

## 📘 **Usage**
For **detailed setup and usage guides**, visit our [documentation](https://docs.rotki.com/).

📌 **Quick Start**:
- Follow the [usage guide](https://docs.rotki.com/usage-guides/).
- Configure settings & import your addresses.
- Start managing and analyzing your portfolio! 🚀

---

<div id="changelog"></div>

## 📜 **Changelog**
Stay up to date with rotki's latest features and improvements:

📌 **[Full Changelog](https://rotki.readthedocs.io/en/latest/changelog.html)**  
📌 **[Release Notes](https://github.com/rotki/rotki/releases)**  

---

<div id="contribute"></div>

## 🤝 **Contribute**
We welcome contributions from the community! 🎉

🔹 **Getting Started**:
- Read the [Contribution Guide](CONTRIBUTING.md)
- Explore the [Developer Guide](https://docs.rotki.com/contribution-guides/)
- Check out [Open Issues](https://github.com/rotki/rotki/issues)

---

### Contributors

We are thankful to all the people who have contributed to rotki.

<a href="https://github.com/rotki/rotki/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=rotki/rotki&max=999&anon=1&columns=12" />
</a>

---

<div id="get-in-touch"></div>

## 📢 **Get in Touch**
Need help or want to discuss features? Connect with us!

### 💬 **Community & Support**
[![Discord](https://img.shields.io/badge/Join%20our%20Discord-5865F2?logo=discord&logoColor=white&style=for-the-badge)](https://discord.rotki.com)
[![GitHub Discussions](https://img.shields.io/badge/GitHub%20Discussions-181717?logo=github&logoColor=white&style=for-the-badge)](https://github.com/rotki/rotki/discussions)
[![GitHub Issues](https://img.shields.io/badge/Report%20an%20Issue-F05032?logo=github&logoColor=white&style=for-the-badge)](https://github.com/rotki/rotki/issues)  

### 📌 **Follow Us for Updates**
[![Website](https://img.shields.io/badge/Visit%20rotki-1E90FF?logoColor=white&style=for-the-badge)](https://rotki.com)
[![Docs](https://img.shields.io/badge/Read%20the%20Docs-FF4500?logo=read-the-docs&logoColor=white&style=for-the-badge)](https://docs.rotki.com/)
[![X (Twitter)](https://img.shields.io/badge/Follow%20on%20X-000000?logo=x&logoColor=white&style=for-the-badge)](https://x.com/rotkiapp)
[![LinkedIn](https://img.shields.io/badge/Connect%20on%20LinkedIn-0077B5?logo=linkedin&logoColor=white&style=for-the-badge)](https://www.linkedin.com/company/rotki)  

---

<div id="donations"></div>

## 💰 **Donations**
If you find rotki helpful, don't want to purchase a subscription and would like to support its development, you can make a donation using the following cryptocurrency addresses 🚀

📌 **Bitcoin (BTC)**: `1PfvkW8MC7Ns2y8zn6CE2P2t5f19KF8XiW`  
📌 **Ethereum (ETH)**: `rotki.eth` (`0x9531c059098e3d194ff87febb587ab07b30b1306`)  

💡 Your contribution will go directly towards enhancing the project, covering development costs, and supporting ongoing maintenance.

We appreciate every donation, no matter the size. It helps to ensure the project's sustainability and motivates us to continue delivering valuable updates and improvements.

Thank you for considering a donation to support our work!

---

<div id="license"></div>

## 📄 **License**
rotki is open-source and distributed under the **AGPLv3 License**.

📜 **[Read the Full License](https://github.com/rotki/rotki/blob/develop/LICENSE.md)**

### Commercial licensing
If your intended use of rotki (or parts of it) would trigger AGPL obligations (for example: embedding in a proprietary product, redistributing as part of a commercial offering, or offering a hosted/SaaS version), we can offer a commercial license as an alternative to AGPL compliance.

For inquiries contact us: info@rotki.com

<p align="right">(<a href="#top">🔼 Back to top</a>)</p>
