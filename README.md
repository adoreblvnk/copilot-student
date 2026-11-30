# copilot-student

Use GitHub Copilot **Auto** in [OMP (Oh My Pi)](https://github.com/can1357/oh-my-pi) on plans that only allow Auto, such as Copilot Student and Free.

OMP's built-in `github-copilot` provider requests a specific model, which these plans reject with `model_not_supported`. This plugin adds `github-copilot/auto`: it asks Copilot's Auto router which model to use, then sends the request to that model with the session token that unlocks it.

## Install

```sh
omp install https://github.com/adoreblvnk/copilot-student
```

## Sign in

Use OMP's usual Copilot login: run `/login`, choose **GitHub Copilot**, and enter the code shown at `https://github.com/login/device`. An existing Copilot login keeps working.

## Use

Select `github-copilot/auto` in `/model`, or launch with:

```sh
omp --model github-copilot/auto
```

Copilot picks one model per session and keeps it until its session token is close to expiring or the session compacts. OMP records the model that actually answered, for example `gpt-6-luna`.
