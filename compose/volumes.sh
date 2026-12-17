# Shared by backup.sh and restore.sh. Keep the full model (including secrets)
# inside the pipe and return only validated identifiers.
resolve_volumes() {
  local identifiers services
  compose=(docker compose)
  if [[ -z ${COMPOSE_FILE:-} ]]; then
    compose+=(--file "$here/docker-compose.yml")
  fi
  if ! identifiers=$("${compose[@]}" config --format json | jq -er '
    def data_volume($service; $path):
      . as $model |
      [.services[$service].volumes[]? |
        select(.target == $path or (.target | startswith($path + "/")))] |
      select(length == 1) | .[0] |
      select(.target == $path and .type == "volume" and .source and
             (.read_only | not) and (.volume.subpath | not)) |
      .source as $key | $model.volumes[$key] |
      select((.external | not) and (.driver // "local") == "local" and
             (.driver_opts | length) == 0 and (.name | test("^[a-zA-Z0-9][a-zA-Z0-9_.-]+\\z"))) |
      [$key, .name];
    data_volume("postgres"; "/var/lib/postgresql") as $database |
    (if .services.storage then
       # Storage only reads STORAGE_PATH today. Refuse any other storage or object
       # store setting, so that a future remote backend is never copied as an empty disk.
       select(.services.storage.environment | .STORAGE_PATH == "/data" and
         all(keys[]; . == "STORAGE_PATH" or (test("^(STORAGE|S3|AWS|R2)_") | not))) |
       data_volume("storage"; "/data")
     else ["-", "-"] end) as $files |
    select($database[1] != $files[1]) |
    ([.name] + $database + $files) | @tsv
  '); then
    echo "Expected distinct local named volumes at /var/lib/postgresql and /data; remote Storage is unsupported" >&2
    exit 1
  fi
  IFS=$'\t' read -r project postgres_key postgres_volume storage_key storage_volume <<< "$identifiers"
  volumes=("$postgres_volume")
  services_to_create=(postgres)
  if [[ $storage_volume == - ]]; then
    # Only a declared, inactive profile may omit Storage.
    services=$("${compose[@]}" --profile "*" config --services)
    if ! grep -Fxq storage <<< "$services"; then
      echo "Storage is missing from the Compose model" >&2
      exit 1
    fi
    storage_container=$("${compose[@]}" --profile "*" ps --all --quiet storage)
    if [[ -n $storage_container ]]; then
      echo "Storage is disabled but a container still exists; check the active profiles" >&2
      exit 1
    fi
  else
    volumes+=("$storage_volume")
    services_to_create+=(storage)
  fi
}

check_volumes() {
  local names volume
  # A failed inspect cannot distinguish an absent volume from a daemon error.
  if ! names=$(docker volume ls --format '{{.Name}}'); then
    echo "$1: cannot list Docker volumes" >&2
    exit 1
  fi
  for volume in "${volumes[@]}"; do
    if [[ $'\n'$names$'\n' == *$'\n'"$volume"$'\n'* ]]; then
      if [[ $1 == restore ]]; then
        echo "restore: volume $volume already exists; choose a fresh destination" >&2
        exit 1
      fi
    elif [[ $1 == backup ]]; then
      echo "backup: volume $volume is missing" >&2
      exit 1
    fi
  done
}

# A changed override can point at an existing volume unrelated to the container.
check_mount() {
  local container=$4
  if [[ -z $container || $container == *$'\n'* ]] ||
    ! docker inspect --type container --format '{{json .Mounts}}' "$container" |
      jq -e --arg path "$2" --arg name "$3" '
        map(select(.Destination == $path or (.Destination | startswith($path + "/")))) |
        length == 1 and (.[0] | .Destination == $path and .Type == "volume" and .Name == $name and .RW)
      ' >/dev/null; then
    echo "Expected one $1 container mounting $3 at $2" >&2
    exit 1
  fi
}

check_mounts() {
  local postgres_container
  postgres_container=$("${compose[@]}" ps --all --quiet postgres)
  check_mount postgres /var/lib/postgresql "$postgres_volume" "$postgres_container"
  if [[ $storage_volume != - ]]; then
    storage_container=$("${compose[@]}" ps --all --quiet storage)
    check_mount storage /data "$storage_volume" "$storage_container"
  fi
  if ! docker volume inspect "${volumes[@]}" |
    jq -e --arg project "$project" --argjson count "${#volumes[@]}" '
      length == $count and all(.[]; .Driver == "local" and (.Options | length) == 0
        and .Labels["com.docker.compose.project"] == $project)
    ' >/dev/null; then
    echo "Expected local volumes to belong to project $project" >&2
    exit 1
  fi
}
