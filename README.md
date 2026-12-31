# HTT Blender Add-ons

[简体中文](./README.md) · [English](./README_EN.md) · [更新日志](./CHANGELOG.md) · [开源许可 (GPL-3.0-or-later)](./LICENSE)

面向 **Blender 4.2 – 5.2** 的独立开源插件合集，由 `huatiti` 开发与维护。

本仓库采用**单仓集中维护、按需单包下载**结构：你可以只下载自己需要的那一款 `.zip` 安装包直接拖进 Blender 安装，无需下载整个仓库。

---

## 插件列表与单独下载

> 点击下方对应插件的「独立安装包」链接即可只下载该款插件（托管于 [GitHub Releases](https://github.com/huatiti233/HTT-Blender-Addons/releases)）。

| 插件 | 版本 | 适配 Blender | 核心功能 | 独立安装包 | 源码与详细说明 |
| --- | :---: | :---: | --- | :---: | :---: |
| **HTT 工具箱 (HTT Toolbox)** | `v1.10.0` | `4.2 – 5.2` | 单帧/范围渲染测试、PNG 序列检查与无损转 MOV、动画 30→60 FPS 转换、最终画面阴影检查、灯光对准/跟随骨骼/高光亮斑处理、角色水平贴地与模型变动工具 | [htt_toolbox_v1.10.0.zip](https://github.com/huatiti233/HTT-Blender-Addons/releases/latest/download/htt_toolbox_v1.10.0.zip) | [addons/htt_toolbox](./addons/htt_toolbox/README.md) |
| **布料助手 (Cloth Assistant)** | `v3.6.0` | `4.2 – 5.2` | 极速/基础/专业/检测四模式、布料预设与尺寸适配、固定权重绑定、代理碰撞体、单向多层服装逐层烘焙、穿模诊断与 MMD 骨骼物理烘焙检查 | [cloth_assistant_v3.6.0.zip](https://github.com/huatiti233/HTT-Blender-Addons/releases/latest/download/cloth_assistant_v3.6.0.zip) | [addons/cloth_assistant](./addons/cloth_assistant/README.md) |
| **环境助手 (Environment Assistant)** | `v1.3.0` | `4.2 – 5.2` | 30 套 EEVEE+AgX 写实定向人物灯光预设、严格平方反比距离补偿与面部瞄准、10 套程序化世界环境、内置 15 张可离线商用 1K/2K Poly Haven (CC0) HDRI 天空球与整组灯参插帧 | [environment_assistant_v1.3.0.zip](https://github.com/huatiti233/HTT-Blender-Addons/releases/latest/download/environment_assistant_v1.3.0.zip) | [addons/environment_assistant](./addons/environment_assistant/README.md) |

---

## 安装与升级方法

1. 从上方表格或 [GitHub Releases](https://github.com/huatiti233/HTT-Blender-Addons/releases) 下载对应插件的 `.zip` 安装包（**无需解压**）。
2. 如此前安装过旧版本，建议先在 Blender 中**卸载旧版并重启 Blender**。
3. 打开 **编辑 → 偏好设置 → 插件（Add-ons）**，点击右上角下拉菜单选择 **从磁盘安装（Install from Disk…）**，选中下载的 `.zip` 文件。
4. 勾选启用对应插件后，回到 **3D 视图** 按 `N` 打开右侧边栏即可看到对应标签页：
   - HTT 工具箱 → `htt工具箱`
   - 布料助手 → `布料`
   - 环境助手 → `环境助手`

### 校验安装包完整性（可选）

从同一次 Release 下载 `SHA256SUMS.txt` 放进同一目录，在 PowerShell 中核对：

```powershell
Get-FileHash -Algorithm SHA256 .\*.zip | Format-Table Algorithm, Hash, Path -AutoSize
Get-Content .\SHA256SUMS.txt
```

---

## 从源码打包与真机验证

本仓库不提交构建产物，运行打包脚本即可在 `dist/` 下重新生成三款独立安装包与 `SHA256SUMS.txt`（含隐私与结构检查）：

```powershell
python scripts/pack.py
```

如需在本地 Blender 中自动执行安装、启用、面板与核心算子烟测及卸载验证：

```powershell
python scripts/verify_blender.py --blender "D:\blender5.2\blender.exe"
```

---

## 开源许可与第三方素材说明

- **插件源代码**：遵循 **[GNU General Public License v3.0 or later (GPL-3.0-or-later)](./LICENSE)**。每款独立安装包内均随附完整 `LICENSE` 文本。
- **环境助手内置 HDRI 素材**：`addons/environment_assistant/resources/hdri/` 中内置的 15 张 1K/2K 经纬投影 HDRI 均来自 **[Poly Haven](https://polyhaven.com/)**，按源站标注采用 **[CC0](https://polyhaven.com/license)** 许可（可免费与商用），完整文件名与来源清单见 [HDRI_FILES.md](./addons/environment_assistant/resources/hdri/HDRI_FILES.md)。

---

## 反馈与交流

欢迎在 [Issues](https://github.com/huatiti233/HTT-Blender-Addons/issues) 提交 Bug 反馈、Blender 新版本适配问题或功能建议！
