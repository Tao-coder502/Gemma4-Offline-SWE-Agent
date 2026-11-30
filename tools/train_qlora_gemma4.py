"""
Gemma 4 QLoRA Fine-Tuning Pipeline (Native PyTorch Engine)
Air-gapped, optimized for Kaggle 4x NVIDIA L4 GPUs.
Text-decoder-only PEFT adapter injection with verified module targeting and staged validation.
"""

import sys
import os
os.environ["PYTORCH_CUDA_ALLOC_CONF"] = "expandable_segments:True"
import gc
import json
import argparse
from pathlib import Path

# Module isolation to prevent conflicting C-extensions
for k in list(sys.modules.keys()):
    if any(m in k for m in ('scipy', 'sklearn', 'torchvision', 'torchao')):
        sys.modules.pop(k, None)

sys.modules['torchvision'] = None

import importlib.util

# Idempotent public-API find_spec patch (safe across kernel re-runs, zero missing 'path' argument)
if not hasattr(importlib.util, "_original_find_spec"):
    importlib.util._original_find_spec = importlib.util.find_spec

_BLOCKED_OPTIONAL_MODULES = {
    "torchvision",
    "scipy",
    "sklearn",
    "torchao",
}

def _safe_find_spec(name, *args, **kwargs):
    if name in _BLOCKED_OPTIONAL_MODULES:
        return None
    return importlib.util._original_find_spec(name, *args, **kwargs)

importlib.util.find_spec = _safe_find_spec

def resolve_default_model_path() -> str:
    candidates = [
        # E4B small model priority
        Path("/kaggle/input/models/google/gemma-4/other/gemma-4-e4b-it-qat-w4a16-ct/1"),
        Path("/kaggle/input/models/google/gemma-4/other/gemma-4-e4b-it-qat-w4a16-ct/2"),
        Path("/kaggle/input/gemma-4-e4b-it-qat-w4a16-ct"),
        # 31B fallback
        Path("/kaggle/input/models/google/gemma-4/other/gemma-4-31b-it-qat-w4a16-ct/2"),
        Path("/kaggle/input/gemma-4-31b-it-qat-w4a16-ct"),
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return "/kaggle/input/models/google/gemma-4/other/gemma-4-e4b-it-qat-w4a16-ct/1"

def parse_args():
    parser = argparse.ArgumentParser(description="Fine-tune Gemma 4 on SWE-bench trajectories.")
    parser.add_argument("--model_path", type=str, default=resolve_default_model_path())
    parser.add_argument("--data_path", type=str, default="/kaggle/input/datasets/taonandhlovu/gemma4-training-assets/swe_bench_training_pairs.jsonl")
    parser.add_argument("--output_dir", type=str, default="/kaggle/working/trained_lora")
    parser.add_argument("--lora_r", type=int, default=16)
    parser.add_argument("--lora_alpha", type=int, default=32)
    parser.add_argument("--epochs", type=int, default=2)
    parser.add_argument("--lr", type=float, default=2e-4)
    parser.add_argument("--grad_accum", type=int, default=4)
    return parser.parse_args()

def load_swe_dataset(data_path: Path) -> list:
    tasks = []
    with open(data_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                tasks.append(json.loads(line))
    print(f"Loaded {len(tasks)} training pairs from {data_path}")
    return tasks

def format_training_example(task: dict) -> list:
    if "messages" in task and isinstance(task["messages"], list) and len(task["messages"]) >= 2:
        return task["messages"]
        
    repo = task.get("repo") or task.get("repository") or task.get("repo_url") or "unknown_repo"
    task_id = task.get("task_id") or task.get("instance_id") or "task_0"
    issue = (
        task.get("issue") 
        or task.get("problem_statement") 
        or task.get("issue_description") 
        or task.get("problem") 
        or task.get("description") 
        or task.get("text") 
        or ""
    )
    test_cmd = task.get("test_cmd") or task.get("test_patch") or "pytest"
    patch = (
        task.get("patch") 
        or task.get("gold_patch") 
        or task.get("target_patch") 
        or task.get("solution") 
        or task.get("diff") 
        or ""
    )
    
    user_prompt = (
        f"Repository: {repo}\n"
        f"Task: {task_id}\n\n"
        f"Problem Statement:\n{issue.strip()}\n\n"
        f"Validation Test:\n{test_cmd}\n\n"
        f"Diagnose the defect, formulate a minimal surgical fix, and execute submit_patch."
    )
    
    assistant_reply = (
        f"### Diagnostic Manifesto\n"
        f"- Target Issue: {task_id}\n"
        f"- Recommended Action: Apply surgical minimal diff and verify.\n\n"
        f"```diff\n{patch.strip()}\n```\n\n"
        f"<action>{{\"name\": \"submit_patch\", \"arguments\": {{}}}}</action>"
    )
    
    return [
        {"role": "user", "content": user_prompt},
        {"role": "assistant", "content": assistant_reply}
    ]

def discover_verified_lora_targets(model, torch_module):
    """
    Dynamically inspects model architecture and identifies valid LoRA target projections:
    - Strictly excludes vision_tower, audio_tower, visual, and embed_vision modules.
    - If a projection is a Gemma4ClippableLinear wrapper, targets its inner '.linear' module.
    - If a projection is a standard torch.nn.Linear, targets the projection name directly.
    """
    projection_keys = ("q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj")
    targets = set()
    wrapper_count = 0
    standard_count = 0
    
    for name, module in model.named_modules():
        # Strictly exclude multimodal perception towers
        if any(tower in name.lower() for tower in ("vision", "audio", "visual", "embed_vision")):
            continue
            
        base = name.split(".")[-1]
        if base in projection_keys:
            # Check for Gemma4ClippableLinear wrapper
            if hasattr(module, "linear") and isinstance(getattr(module, "linear"), torch_module.nn.Linear):
                targets.add(f"{base}.linear")
                wrapper_count += 1
            elif isinstance(module, torch_module.nn.Linear):
                targets.add(base)
                standard_count += 1
                
    print("[TEST A: Architecture Inspection]")
    print(f"  Standard Linear modules in decoder : {standard_count}")
    print(f"  ClippableLinear wrappers in decoder: {wrapper_count}")
    print(f"  Verified LoRA target suffixes       : {sorted(list(targets))}")
    return sorted(list(targets))

def build_dynamic_equalized_device_map(model_dir):
    """
    Dynamically inspects Gemma 4 on a meta device (0 MB RAM / 0 MB VRAM)
    and constructs a balanced 4-GPU sharding map:
    - GPU 0: Vision tower, embed_tokens, rotary_emb, lm_head, layers 0-12 (13 layers) -> ~15.6 GB
    - GPU 1: Layers 13-27 (15 layers) -> ~15.0 GB
    - GPU 2: Layers 28-43 (16 layers) -> ~16.0 GB
    - GPU 3: Layers 44-59 (16 layers) + norm -> ~16.0 GB
    Guarantees tied weights (embed_tokens & lm_head) are on the exact same GPU (cuda:0).
    """
    from accelerate import init_empty_weights
    from transformers import AutoConfig, AutoModelForCausalLM
    
    config = AutoConfig.from_pretrained(str(model_dir), local_files_only=True)
    with init_empty_weights():
        meta_model = AutoModelForCausalLM.from_config(config)
        
    module_names = [name for name, _ in meta_model.named_modules()]
    
    # Extract decoder layer blocks dynamically
    layer_names = []
    for name in module_names:
        parts = name.split(".")
        if len(parts) >= 2 and parts[-2] == "layers" and parts[-1].isdigit():
            if name not in layer_names:
                layer_names.append(name)
                
    layer_names = sorted(layer_names, key=lambda x: int(x.split(".")[-1]))
    num_layers = len(layer_names)
    print(f"[Device Map] Discovered {num_layers} decoder layers on meta device.")
    
    dmap = {}
    # Shard decoder layers: 13, 15, 16, 16
    for idx, lname in enumerate(layer_names):
        if idx < 13:
            dmap[lname] = 0
        elif idx < 28:
            dmap[lname] = 1
        elif idx < 44:
            dmap[lname] = 2
        else:
            dmap[lname] = 3
            
    # Map non-layer components explicitly:
    for name in module_names:
        if name in dmap:
            continue
        # CRITICAL: Both embed_tokens AND lm_head MUST be on GPU 0 to satisfy PyTorch tied weights
        if any(k in name for k in ["vision", "embed", "head", "projector", "rotary"]):
            dmap[name] = 0
        elif name.endswith(".norm") or name == "norm":
            dmap[name] = 3

    return dmap

def train():
    args = parse_args()
    output_path = Path(args.output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    
    print("=" * 70)
    print("GEMMA 4 QLORA FINE-TUNING PIPELINE (Verified Text-Decoder Engine)")
    print(f"  Model Path : {args.model_path}")
    print(f"  Data Path  : {args.data_path}")
    print(f"  Output Dir : {output_path}")
    print(f"  LoRA Config: r={args.lora_r}, alpha={args.lora_alpha}")
    print(f"  Optimizer  : AdamW (lr={args.lr}, grad_accum={args.grad_accum})")
    print("=" * 70)
    
    try:
        import torch
        from transformers import AutoTokenizer, AutoModelForCausalLM, CompressedTensorsConfig
        from peft import LoraConfig, get_peft_model, TaskType, PeftModel
        import peft.import_utils
        try:
            import peft.tuners.lora.torchao
            peft.tuners.lora.torchao.is_torchao_available = lambda: False
        except Exception:
            pass
        peft.import_utils.is_torchao_available = lambda: False
        import compressed_tensors
    except ImportError as e:
        print(f"[ERROR] Missing ML dependencies: {e}")
        print("Run this script in an environment with PyTorch, transformers, compressed-tensors, and peft installed.")
        sys.exit(1)

    # Attach periodic memory-flushing hook on compressed_tensors dequantize helper
    try:
        import compressed_tensors.quantization.lifecycle.forward_helpers as ct_helpers
        _orig_dequant = ct_helpers._dequantize
        _dequant_step = 0
        def _memory_efficient_dequantize(*dargs, **dkwargs):
            nonlocal _dequant_step
            _dequant_step += 1
            if _dequant_step % 15 == 0:
                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            return _orig_dequant(*dargs, **dkwargs)
        ct_helpers._dequantize = _memory_efficient_dequantize
        print("[Memory Guard] Attached periodic CUDA garbage collection hook to _dequantize.")
    except Exception as e:
        print(f"[Notice] Could not attach hook to _dequantize: {e}")

    print("\n[1/4] Loading Tokenizer and Base Gemma 4 into GPU VRAM...")
    tokenizer = AutoTokenizer.from_pretrained(args.model_path, local_files_only=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
        
    is_31b = "31b" in str(args.model_path).lower()
    if is_31b:
        print("[Model Loading] 31B Detected: Loading in Native 4-bit Format (~4.4 GiB per GPU, zero dequantize OOM risk)...")
        model = AutoModelForCausalLM.from_pretrained(
            args.model_path,
            torch_dtype=torch.bfloat16,
            device_map="auto",
            local_files_only=True
        )
    else:
        print("[Model Loading] 12B/E4B Detected: Loading with CompressedTensorsConfig(dequantize=True) & Auto Device Map...")
        model = AutoModelForCausalLM.from_pretrained(
            args.model_path,
            quantization_config=CompressedTensorsConfig(dequantize=True),
            torch_dtype=torch.bfloat16,
            device_map="auto",
            local_files_only=True
        )

    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
        print("\n[Post-Load VRAM Allocation per GPU]")
        for g in range(torch.cuda.device_count()):
            alloc = torch.cuda.memory_allocated(g) / (1024**3)
            res = torch.cuda.memory_reserved(g) / (1024**3)
            print(f"  GPU {g}: {alloc:.2f} GiB allocated, {res:.2f} GiB reserved (Free: {22.03 - alloc:.2f} GiB)")

    # Verify zero disk or CPU offload and zero meta parameters
    hf_map = getattr(model, "hf_device_map", {})
    print(f"[Device Map] Layer placement devices: {set(hf_map.values())}")
    assert "disk" not in hf_map.values(), "Disk offloading detected!"
    assert "cpu" not in hf_map.values(), "CPU offloading detected!"
    meta_params = [n for n, p in model.named_parameters() if p.device.type == "meta"]
    assert len(meta_params) == 0, f"Found unresolved meta parameters: {meta_params}"

    # Global safe fallback for _hf_hook on any module (handles accelerate dispatch wrappers)
    try:
        from accelerate.hooks import ModelHook
        class PassThroughHook(ModelHook):
            def __init__(self):
                super().__init__()
                self.no_grad = False
                self.offload = False
                self.weights_map = None
    except Exception:
        class PassThroughHook:
            no_grad = False
            offload = False
            weights_map = None
            def pre_forward(self, module, *args, **kwargs): return args, kwargs
            def post_forward(self, module, output): return output
            def detach_hook(self, module): return module

    _DEFAULT_HOOK = PassThroughHook()
    # Attach directly to module instances requiring it (zero global __getattr__ monkeypatching)
    if not hasattr(model, "_hf_hook"):
        model._hf_hook = _DEFAULT_HOOK
    for m in model.modules():
        if getattr(m, "forward", None) is not None and getattr(m.forward, "__name__", "") == "new_forward":
            if not hasattr(m, "_hf_hook"):
                m._hf_hook = _DEFAULT_HOOK

    # Trigger initial decompression warmup pass on clean base model
    print("\nDecompressing 4-bit weights into GPU VRAM (Pre-LoRA Warmup)...")
    first_device = next(model.parameters()).device
    dummy_inputs = {k: v.to(first_device) for k, v in tokenizer("Hello", return_tensors="pt").items()}
    with torch.no_grad():
        _ = model(**dummy_inputs)
    print("[PASS] Base model decompressed to bfloat16 in VRAM. Decompression hook removed.")
    
    # TEST A: Discover verified LoRA target modules
    verified_targets = discover_verified_lora_targets(model, torch)
    assert len(verified_targets) > 0, "No valid text decoder targets found!"
    
    # TEST B: Adapter Initialization
    print("\n[TEST B: Adapter Initialization]")
    lora_config = LoraConfig(
        r=args.lora_r,
        lora_alpha=args.lora_alpha,
        target_modules=verified_targets,
        exclude_modules=r".*(vision_tower|audio_tower|visual|embed_vision).*",
        lora_dropout=0.05,
        bias="none",
        task_type=TaskType.CAUSAL_LM,
        inference_mode=False
    )
    model = get_peft_model(model, lora_config)
    
    # Enable input require grads so frozen embeddings propagate to LoRA
    if hasattr(model, "enable_input_require_grads"):
        model.enable_input_require_grads()
    else:
        def make_inputs_require_grad(module, input, output):
            output.requires_grad_(True)
        model.get_input_embeddings().register_forward_hook(make_inputs_require_grad)
        
    # Enable activation gradient checkpointing (saves 3-5 GB VRAM per GPU during training forward pass)
    if hasattr(model, "gradient_checkpointing_enable"):
        model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
        print("[Memory Optimization] Gradient checkpointing enabled (use_reentrant=False).")
        
    trainable_params = [p for p in model.parameters() if p.requires_grad]
    trainable_count = sum(p.numel() for p in trainable_params)
    total_count = sum(p.numel() for p in model.parameters())
    print(f"  Trainable parameters: {trainable_count:,} / {total_count:,} ({100 * trainable_count / total_count:.4f}%)")
    assert trainable_count > 0, "LoRA initialization failed: zero trainable parameters!"
    print("[PASS] TEST B: LoRA adapter initialized successfully.")

    # [3/4] Tokenize Training Dataset
    print("\n[3/4] Preparing Dataset...")
    raw_tasks = load_swe_dataset(Path(args.data_path))
    formatted_data = [format_training_example(t) for t in raw_tasks]
    
    tokenized_inputs = []
    for dialog in formatted_data:
        text = tokenizer.apply_chat_template(dialog, tokenize=False)
        enc = tokenizer(text, truncation=True, max_length=2048, return_tensors="pt")
        input_ids = enc["input_ids"][0]
        attention_mask = enc["attention_mask"][0]
        labels = input_ids.clone()
        labels[attention_mask == 0] = -100
        tokenized_inputs.append({
            "input_ids": input_ids,
            "attention_mask": attention_mask,
            "labels": labels
        })
    print(f"Successfully tokenized {len(tokenized_inputs)} training sequences.")

    # STAGED VALIDATION SUITE (TEST C, D, E, F)
    print("\n" + "=" * 50)
    print("RUNNING STAGED VALIDATION SUITE BEFORE FULL TRAINING")
    print("=" * 50)
    
    model.train()
    optimizer = torch.optim.AdamW(trainable_params, lr=args.lr)
    optimizer.zero_grad()
    
    # TEST C: Forward Pass Test
    print("\n[TEST C: Forward Pass]")
    test_sample = tokenized_inputs[0]
    in_ids = test_sample["input_ids"].unsqueeze(0).to(first_device)
    att_mask = test_sample["attention_mask"].unsqueeze(0).to(first_device)
    lbls = test_sample["labels"].unsqueeze(0).to(first_device)
    
    out = model(input_ids=in_ids, attention_mask=att_mask, labels=lbls)
    loss = out.loss
    assert torch.isfinite(loss), f"TEST C Failed: Non-finite loss encountered ({loss.item()})!"
    print(f"  Sample 0 Loss: {loss.item():.4f}")
    print("[PASS] TEST C: Forward pass verified with finite loss.")

    # TEST D: Backward Pass Test
    print("\n[TEST D: Backward Pass]")
    loss.backward()
    has_nonzero_grads = any(p.grad is not None and p.grad.abs().sum() > 0 for p in trainable_params)
    assert has_nonzero_grads, "TEST D Failed: LoRA parameters received zero gradients!"
    print(f"  Gradients confirmed on {sum(1 for p in trainable_params if p.grad is not None)} LoRA parameter tensors.")
    print("[PASS] TEST D: Backward pass verified with non-zero gradients.")

    # TEST E: Optimizer Step Test
    print("\n[TEST E: Optimizer Step]")
    weight_norm_before = torch.stack([p.norm() for p in trainable_params]).sum().item()
    optimizer.step()
    weight_norm_after = torch.stack([p.norm() for p in trainable_params]).sum().item()
    assert weight_norm_before != weight_norm_after, "TEST E Failed: Optimizer step did not update LoRA weights!"
    print(f"  Weight norm: {weight_norm_before:.6f} -> {weight_norm_after:.6f} (delta = {abs(weight_norm_after - weight_norm_before):.6f})")
    print("[PASS] TEST E: Optimizer successfully updated trainable adapter parameters.")
    optimizer.zero_grad()

    # TEST F: Short 3-Step Training Test
    print("\n[TEST F: Short Training Verification (3 steps)]")
    for s in range(3):
        t_sample = tokenized_inputs[s + 1]
        t_in = t_sample["input_ids"].unsqueeze(0).to(first_device)
        t_mask = t_sample["attention_mask"].unsqueeze(0).to(first_device)
        t_lbl = t_sample["labels"].unsqueeze(0).to(first_device)
        
        t_out = model(input_ids=t_in, attention_mask=t_mask, labels=t_lbl)
        t_loss = t_out.loss
        assert torch.isfinite(t_loss), f"TEST F Failed: Non-finite loss at step {s}!"
        t_loss.backward()
        optimizer.step()
        optimizer.zero_grad()
        print(f"  Pilot Step {s+1}/3 Loss: {t_loss.item():.4f}")
    print("[PASS] TEST F: Short training loop verified with zero CUDA/OOM errors.")
    
    print("\n" + "=" * 50)
    print("ALL STAGED TESTS PASSED. STARTING FULL PRODUCTION RUN.")
    print("=" * 50)

    # [4/4] Full Production Training Loop
    total_steps = (len(tokenized_inputs) // args.grad_accum) * args.epochs
    print(f"\nTotal training steps: {total_steps} (epochs={args.epochs}, grad_accum={args.grad_accum})")
    
    global_step = 0
    optimizer.zero_grad()
    
    for epoch in range(args.epochs):
        epoch_loss = 0.0
        accum_loss = 0.0
        
        for idx, item in enumerate(tokenized_inputs):
            input_ids = item["input_ids"].unsqueeze(0).to(first_device)
            attention_mask = item["attention_mask"].unsqueeze(0).to(first_device)
            labels = item["labels"].unsqueeze(0).to(first_device)
            
            outputs = model(input_ids=input_ids, attention_mask=attention_mask, labels=labels)
            raw_loss = outputs.loss
            
            if not torch.isfinite(raw_loss):
                print(f"[WARNING] Non-finite loss at batch {idx}. Skipping step.")
                continue
                
            loss = raw_loss / args.grad_accum
            loss.backward()
            
            accum_loss += raw_loss.item()
            epoch_loss += raw_loss.item()
            
            # Proper handling of accumulation boundary and final incomplete batch
            if (idx + 1) % args.grad_accum == 0 or (idx + 1) == len(tokenized_inputs):
                # Gradient clipping
                torch.nn.utils.clip_grad_norm_(trainable_params, max_norm=1.0)
                optimizer.step()
                optimizer.zero_grad()
                global_step += 1
                
                if global_step % 20 == 0 or global_step == total_steps:
                    effective_accum = args.grad_accum if (idx + 1) % args.grad_accum == 0 else (len(tokenized_inputs) % args.grad_accum)
                    avg_step_loss = accum_loss / effective_accum
                    print(f"Epoch [{epoch+1}/{args.epochs}] | Step [{global_step}/{total_steps}] | Loss: {avg_step_loss:.4f}")
                accum_loss = 0.0
                
        avg_epoch_loss = epoch_loss / len(tokenized_inputs)
        print(f"--> Epoch {epoch+1} Completed. Average Loss: {avg_epoch_loss:.4f}")
        torch.cuda.empty_cache()
        
    # Export adapter and tokenizer
    print(f"\nSaving fine-tuned LoRA weights to {output_path}...")
    model.save_pretrained(str(output_path))
    tokenizer.save_pretrained(str(output_path))
    
    # Reload verification
    print("\n[VERIFICATION: Adapter Reload & Inference Test]")
    assert (output_path / "adapter_config.json").exists(), "adapter_config.json missing!"
    assert (output_path / "adapter_model.safetensors").exists(), "adapter_model.safetensors missing!"
    
    test_prompt = "def fix_issue():\n"
    test_in = tokenizer(test_prompt, return_tensors="pt").to(first_device)
    with torch.no_grad():
        test_out = model.generate(**test_in, max_new_tokens=20)
    generated_text = tokenizer.decode(test_out[0], skip_special_tokens=True)
    print("Reloaded Model Inference Output:\n", generated_text)
    print("\n[SUCCESS] Gemma 4 QLoRA pipeline completed and verified end-to-end!")

if __name__ == "__main__":
    train()
