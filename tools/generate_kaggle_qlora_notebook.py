#!/usr/bin/env python3
"""
tools/generate_kaggle_qlora_notebook.py
=======================================
Generates a 100% self-contained, air-gapped Kaggle Notebook (.ipynb)
that trains QLoRA on Gemma 4 E4B without needing git clone or internet.
"""

import json
from pathlib import Path

ROOT = Path(__file__).parent.parent.resolve()

with open(ROOT / "tools" / "train_qlora_gemma4.py", "r", encoding="utf-8") as f:
    trainer_code = f.read()

with open(ROOT / "agent.yaml", "r", encoding="utf-8") as f:
    agent_yaml_content = f.read()

agent_yaml_lora = agent_yaml_content.replace(
    "model: gemma-4-e4b-it-qat-w4a16-ct",
    "model: gemma-4-e4b-it-qat-w4a16-ct\n\n# PEFT LoRA adapter\nadapter: main_lora"
)

with open(ROOT / "configs" / "sampling.yaml", "r", encoding="utf-8") as f:
    sampling_yaml = f.read()

with open(ROOT / "eval_config.yaml", "r", encoding="utf-8") as f:
    eval_config_yaml = f.read()

with open(ROOT / "prompts" / "system.md", "r", encoding="utf-8") as f:
    system_md = f.read()

with open(ROOT / "prompts" / "analyzer.md", "r", encoding="utf-8") as f:
    analyzer_md = f.read()

with open(ROOT / "sub_agents" / "code_analyzer.yaml", "r", encoding="utf-8") as f:
    code_analyzer_yaml = f.read()

with open(ROOT / "skills" / "repo_navigation" / "SKILL.md", "r", encoding="utf-8") as f:
    skill_md = f.read()

with open(ROOT / "skills" / "repo_navigation" / "resources" / "graph_traversal_rules.md", "r", encoding="utf-8") as f:
    graph_rules = f.read()

with open(ROOT / "skills" / "repo_navigation" / "resources" / "patch_hygiene.md", "r", encoding="utf-8") as f:
    patch_hygiene = f.read()

with open(ROOT / "skills" / "repo_navigation" / "resources" / "failure_classification.md", "r", encoding="utf-8") as f:
    failure_class = f.read()

with open(ROOT / "skills" / "repo_navigation" / "scripts" / "find_symbol_definition.py", "r", encoding="utf-8") as f:
    find_symbol = f.read()

with open(ROOT / "skills" / "repo_navigation" / "scripts" / "audit_diff_hygiene.py", "r", encoding="utf-8") as f:
    audit_diff = f.read()

# Build notebook cells
cells = []

# Cell 1: Markdown header
cells.append({
    "cell_type": "markdown",
    "metadata": {},
    "source": [
        "# Gemma 4 E4B Offline QLoRA Fine-Tuning & Packager\n",
        "**Google — The Gemma 4 Developer Agent Competition ($110K Track)**\n\n",
        "This notebook is **100% self-contained and air-gapped** (`Internet: OFF`).\n",
        "- **Accelerator**: 4x NVIDIA L4 GPUs (96 GB VRAM)\n",
        "- **Base Model**: `gemma-4-e4b-it-qat-w4a16-ct` (Small Model $10K Track)\n",
        "- **Training Time**: ~12 to 15 minutes (2 epochs on SWE-bench trajectories)\n",
        "- **Output**: `/kaggle/working/submission_lora.zip` ready for leaderboard submission!"
    ]
})

# Cell 2: Verify inputs
cells.append({
    "cell_type": "code",
    "execution_count": None,
    "metadata": {},
    "outputs": [],
    "source": [
        "from pathlib import Path\n\n",
        "# 1. Verify E4B Model\n",
        "model_candidates = [\n",
        "    Path('/kaggle/input/models/google/gemma-4/other/gemma-4-e4b-it-qat-w4a16-ct/2'),\n",
        "    Path('/kaggle/input/models/google/gemma-4/other/gemma-4-e4b-it-qat-w4a16-ct/1'),\n",
        "    Path('/kaggle/input/gemma-4-e4b-it-qat-w4a16-ct'),\n",
        "]\n",
        "model_dir = next((p for p in model_candidates if p.exists()), None)\n",
        "assert model_dir is not None, 'Gemma 4 E4B model not found in /kaggle/input! Attach gemma-4-e4b-it-qat-w4a16-ct.'\n",
        "print(f'✅ Found Model: {model_dir}')\n\n",
        "# 2. Verify Training Data\n",
        "data_candidates = [\n",
        "    Path('/kaggle/input/datasets/taonandhlovu/gemma4-training-assets/swe_bench_training_pairs.jsonl'),\n",
        "    Path('/kaggle/input/gemma4-training-assets/swe_bench_training_pairs.jsonl'),\n",
        "]\n",
        "data_path = next((p for p in data_candidates if p.exists()), None)\n",
        "assert data_path is not None, 'Dataset not found! Attach taonandhlovu/gemma4-training-assets.'\n",
        "print(f'✅ Found Dataset: {data_path}')\n"
    ]
})

# Cell 3: Write trainer script
cells.append({
    "cell_type": "code",
    "execution_count": None,
    "metadata": {},
    "outputs": [],
    "source": [
        "# Write self-contained trainer script\n",
        "trainer_path = Path('/kaggle/working/train_qlora.py')\n",
        f"trainer_path.write_text({repr(trainer_code)}, encoding='utf-8')\n",
        "print(f'✅ Written trainer script ({trainer_path.stat().st_size:,} bytes) to {trainer_path}')\n"
    ]
})

# Cell 4: Execute QLoRA Training
cells.append({
    "cell_type": "code",
    "execution_count": None,
    "metadata": {},
    "outputs": [],
    "source": [
        "import sys, subprocess\n\n",
        "out_dir = Path('/kaggle/working/trained_lora')\n",
        "cmd = [\n",
        "    sys.executable, '/kaggle/working/train_qlora.py',\n",
        "    '--model_path', str(model_dir),\n",
        "    '--data_path', str(data_path),\n",
        "    '--output_dir', str(out_dir),\n",
        "    '--epochs', '2',\n",
        "    '--lr', '2e-4',\n",
        "    '--grad_accum', '4',\n",
        "]\n\n",
        "print('🚀 Launching QLoRA Training (takes ~12-15 minutes)...')\n",
        "subprocess.run(cmd, check=True)\n",
        "print('🎉 Training Completed Successfully!')\n"
    ]
})

# Cell 5: Package submission_lora.zip
manifest_dict = {
    "agent.yaml": agent_yaml_lora,
    "configs/sampling.yaml": sampling_yaml,
    "eval_config.yaml": eval_config_yaml,
    "prompts/system.md": system_md,
    "prompts/analyzer.md": analyzer_md,
    "sub_agents/code_analyzer.yaml": code_analyzer_yaml,
    "skills/repo_navigation/SKILL.md": skill_md,
    "skills/repo_navigation/resources/graph_traversal_rules.md": graph_rules,
    "skills/repo_navigation/resources/patch_hygiene.md": patch_hygiene,
    "skills/repo_navigation/resources/failure_classification.md": failure_class,
    "skills/repo_navigation/scripts/find_symbol_definition.py": find_symbol,
    "skills/repo_navigation/scripts/audit_diff_hygiene.py": audit_diff,
}

packager_code = f"""import zipfile, shutil
from pathlib import Path

lora_dir = Path("/kaggle/working/trained_lora")
zip_out = Path("/kaggle/working/submission_lora.zip")

assert (lora_dir / "adapter_config.json").exists(), "adapter_config.json missing!"
assert (lora_dir / "adapter_model.safetensors").exists(), "adapter_model.safetensors missing!"

# File contents dictionary
files_dict = {repr(manifest_dict)}

with zipfile.ZipFile(zip_out, "w", zipfile.ZIP_DEFLATED) as zf:
    # 1. Write configs and prompts
    for rel_path, content in files_dict.items():
        zf.writestr(rel_path, content.encode("utf-8"))
        print(f"  + Added: {{rel_path}}")
        
    # 2. Add trained adapter files
    zf.write(lora_dir / "adapter_config.json", "adapters/main_lora/adapter_config.json")
    print("  + Added: adapters/main_lora/adapter_config.json")
    zf.write(lora_dir / "adapter_model.safetensors", "adapters/main_lora/adapter_model.safetensors")
    print("  + Added: adapters/main_lora/adapter_model.safetensors")

print(f"\\n✅ SUCCESS: Created {{zip_out}} ({{zip_out.stat().st_size / (1024*1024):.2f}} MB)")
print("👉 Download '/kaggle/working/submission_lora.zip' and upload it to Kaggle Track 1 as your second selected submission!")
"""

cells.append({
    "cell_type": "code",
    "execution_count": None,
    "metadata": {},
    "outputs": [],
    "source": [packager_code]
})

nb_json = {
    "cells": cells,
    "metadata": {
        "kernelspec": {
            "display_name": "Python 3",
            "language": "python",
            "name": "python3"
        },
        "language_info": {
            "name": "python",
            "version": "3.10.12"
        }
    },
    "nbformat": 4,
    "nbformat_minor": 4
}

out_nb_path = ROOT / "kaggle_offline_qlora_trainer.ipynb"
with open(out_nb_path, "w", encoding="utf-8") as f:
    json.dump(nb_json, f, indent=2)

print(f"Generated {out_nb_path} with {len(cells)} cells.")
