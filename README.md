# copilot-student

Use GitHub Copilot **Auto** on plans that only allow Auto, such as Copilot
Student and Free, in [OMP (Oh My Pi)](https://github.com/can1357/oh-my-pi) and
[Hermes](https://github.com/NousResearch/hermes-agent).

## omp

### Install

```sh
omp plugin install https://github.com/adoreblvnk/copilot-student
```

### Update

```sh
omp plugin upgrade copilot-student
```

### Sign in

Run `/login` and choose **GitHub Copilot**.

### Use

Select `github-copilot/auto` in `/model`, or launch with:

```sh
omp --model github-copilot/auto
```

## Hermes

### Install

```sh
hermes plugins install adoreblvnk/copilot-student/hermes
```

### Update

```sh
hermes plugins update copilot-student
```

### Sign in

Run device-code login, or set `COPILOT_GITHUB_TOKEN`, `GH_TOKEN`, or `GITHUB_TOKEN`:

```sh
hermes auth add copilot-student
```

### Use

Run `hermes model` and choose **GitHub Copilot Auto** (`copilot-student`), switch in chat with `/model auto --provider copilot-student`, or launch with:

```sh
hermes chat --provider copilot-student --model auto
```
