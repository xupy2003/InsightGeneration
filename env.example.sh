# Copy to env.sh (kept out of version control by .gitignore), fill in, and `source env.sh` before running the
# Engine or the Student. Only the variables that differ from the defaults are needed.

# OpenAI API key of the teacher model (graph explorer and reviewer; later the grader and the insight writer).
export OPENAI_API_KEY=

# ICPC WF archive: one directory per problem (<year>/<L>-<slug>/ with statement.txt, data/sample, data/secret,
# solution.tex, solution.cpp) plus _verify/judging.json. Default: data/ICPC_WF in this repository.
export WF_ARCHIVE=/path/to/ICPC_WF

# Local model weights, one directory per model (Qwen3.6-35B-A3B/). The Student's local vLLM backend needs them;
# the OpenRouter backend only uses the tokenizer, when present. The Engine's continuations need each student's
# tokenizer.json: Qwen3.6-35B-A3B/tokenizer.json and gemma-4-31B-it/tokenizer.json (from the Hugging Face repos
# Qwen/Qwen3.6-35B-A3B and google/gemma-4-31B-it). Default: models/ in this repository.
# export MODELS_DIR=/path/to/models

# OpenRouter key of the students (Student/): this variable, or a file named apikey at the repository root.
# export OPENROUTER_API_KEY=

# Student's local backend on Slurm (launch.sh, student.sh): the account, conda's profile script, the conda env.
# export SBATCH_ACCOUNT=
# export CONDA_SH=/path/to/anaconda3/etc/profile.d/conda.sh
# export CONDA_ENV=qwen
