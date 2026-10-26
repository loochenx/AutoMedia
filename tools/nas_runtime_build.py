"""Build an offline code release without inheriting an ever-growing layer chain."""

import argparse
import json
from pathlib import Path
import re
import subprocess


def _value(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace('$', r'\$')


def runtime_dockerfile(base_image: str, config: dict) -> str:
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/@:-]*', base_image):
        raise ValueError('invalid_base_image')
    if config.get('OnBuild'):
        raise ValueError('onbuild_runtime_not_supported')
    lines = [f'FROM {base_image} AS runtime_source', 'FROM scratch',
             'COPY --from=runtime_source / /']
    for entry in config.get('Env') or ():
        key, separator, value = entry.partition('=')
        if not separator or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
            raise ValueError('invalid_runtime_environment')
        lines.append(f'ENV {key}={_value(value)}')
    for key, value in (config.get('Labels') or {}).items():
        lines.append(f'LABEL {_value(key)}={_value(value)}')
    if config.get('Shell'):
        lines.append('SHELL '+json.dumps(config['Shell']))
    lines.extend(['USER root', 'RUN rm -rf /app/app /app/WebFrontend/dist',
        'COPY app/ /app/app/', 'COPY WebFrontend/dist/ /app/WebFrontend/dist/',
        'RUN chown -R 1000:1001 /app/app /app/WebFrontend/dist'])
    if config.get('WorkingDir'):
        lines.append('WORKDIR '+_value(config['WorkingDir']))
    if config.get('User'):
        lines.append('USER '+config['User'])
    if config.get('Volumes'):
        lines.append('VOLUME '+json.dumps(sorted(config['Volumes'])))
    if config.get('ExposedPorts'):
        lines.append('EXPOSE '+' '.join(sorted(config['ExposedPorts'])))
    if config.get('StopSignal'):
        lines.append('STOPSIGNAL '+config['StopSignal'])
    health = config.get('Healthcheck') or {}
    test = health.get('Test') or []
    if test == ['NONE']:
        lines.append('HEALTHCHECK NONE')
    elif test:
        options = []
        for name, option in (('Interval','interval'),('Timeout','timeout'),
                             ('StartPeriod','start-period'),('StartInterval','start-interval')):
            if health.get(name):
                options.append(f'--{option}={int(health[name])}ns')
        if health.get('Retries'):
            options.append('--retries='+str(int(health['Retries'])))
        if test[0] == 'CMD':
            command = json.dumps(test[1:])
        elif test[0] == 'CMD-SHELL' and len(test) == 2:
            command = test[1]
        else:
            raise ValueError('invalid_runtime_healthcheck')
        lines.append('HEALTHCHECK '+' '.join([*options,'CMD',command]))
    for field, instruction in (('Entrypoint','ENTRYPOINT'),('Cmd','CMD')):
        if config.get(field) is not None:
            lines.append(instruction+' '+json.dumps(config[field]))
    return '\n'.join(lines)+'\n'


def runtime_ignore(existing: str) -> str:
    # Full builds generate dist in a Node stage and exclude local output.
    # Offline builds explicitly consume that prebuilt output, without widening
    # access to credentials, live data or dependency caches in the context.
    return existing.rstrip() + '\n!WebFrontend/dist\n!WebFrontend/dist/**\n' + (
        '.env\n.env.*\n**/.env\n**/.env.*\ndata\n.git\n.venv\nWebFrontend/node_modules\n'
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-image', required=True)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    original = json.loads(subprocess.check_output(['docker','image','inspect',args.base_image]))[0]
    args.output.write_text(runtime_dockerfile(args.base_image, original['Config']))
    ignore = args.output.parent / '.dockerignore'
    args.output.with_name(args.output.name + '.dockerignore').write_text(
        runtime_ignore(ignore.read_text() if ignore.exists() else '')
    )


if __name__ == '__main__':
    main()
