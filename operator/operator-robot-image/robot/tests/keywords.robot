*** Variables ***

${RABBITMQ_HOST}    %{RABBITMQ_HOST}
${RABBITMQ_PORT}    %{RABBITMQ_PORT}
${AMQP_PORT}        %{AMQP_PORT}
${TIMEOUT}          10
${TEST_USER}        robottestuser
${TEST_VHOST}       robottestvhost
${TEST_QUEUE}       testQueue
${TEST_PASSWORD}    123456
${NEW_PASS}         testpassword
${NAMESPACE}        %{NAMESPACE}
${RABBIT_IS_MANAGED_BY_OPERATOR}    %{RABBIT_IS_MANAGED_BY_OPERATOR}
${RABBITMQ_BACKUP_DAEMON}    %{RABBITMQ_BACKUP_DAEMON=rabbitmq-backup-daemon}

*** Settings ***

Variables         %{ROBOT_HOME}/SecretData.py
Library           PlatformLibrary  managed_by_operator=%{RABBIT_IS_MANAGED_BY_OPERATOR}
Library           Collections
Library           String
Library           ./lib/NCRabbitMQLibrary.py  host=${RABBITMQ_HOST}
...               port=${RABBITMQ_PORT}
...               rmquser=${RMQUSER}
...               rmqpassword=${RMQPASSWORD}
...               timeout=${TIMEOUT}
...               backuper_host=${RABBITMQ_BACKUP_DAEMON}
...               managed_by_operator=${RABBIT_IS_MANAGED_BY_OPERATOR}
Library           ./lib/CloudResourcesLibrary.py

*** Keywords ***

Check Secret
    [Arguments]  ${secret_name}  ${namespace}=${NAMESPACE}
    ${response}=  Get Secret  ${secret_name}  ${namespace}
    RETURN  ${response}

Preparation Test Data
    Get All Rabbit Pods

Get All Rabbit Pods
    ${rabbit_pods}=  Get Pods  ${NAMESPACE}
    ${pod_names}=  Get Pods By Mask  ${rabbit_pods}  rmqlocal
    Set Suite Variable  ${pod_names}

Cleanup Test Data
    Delete User If Exist
    Delete Vhost If Exist
    Delete Queue If Exist
    Run Keyword And Ignore Error  Close All Rabbitmq Connections

Delete User If Exist
    ${status}=  Run Keyword And Return Status  Check User
    Run Keyword If  '${status}'=='True'  Clean User

Delete Vhost If Exist
    ${status}=  Run Keyword And Return Status  Check Vhost
    Run Keyword If  '${status}'=='True'  Clean Vhost

Delete Queue If Exist
    ${status}=  Queue Exist  ${TEST_VHOST}  ${TEST_QUEUE}
    Run Keyword If  '${status}'=='True'  Delete Queue  ${TEST_VHOST}  ${TEST_QUEUE}

Clean User
    Delete Test User  ${TEST_USER}
    ${users}=  Get Users
    Should Not Contain  ${users}  ${TEST_USER}

Clean Vhost
    ${r}=  Delete Vhost  ${TEST_VHOST}
    ${vhosts}=  Get Vhosts
    Should Not Contain  ${vhosts}  ${TEST_VHOST}

Check User
    ${users}=   Get Users
    Should Contain  ${users}    ${TEST_USER}

Check Vhost
    ${vhosts}=  Get Vhosts
    Should Contain  ${vhosts}   ${TEST_VHOST}

Create And Check Queue
    [Arguments]  ${queue_type}=${EMPTY}
    Run Keyword If  '${queue_type}'=='quorum'
    ...  NCRabbitMQLibrary.Create Queue  vhost=${TEST_VHOST}  queue=${TEST_QUEUE}  node_number=${0}  queue_type=quorum
    ...  ELSE  NCRabbitMQLibrary.Create Queue  vhost=${TEST_VHOST}  queue=${TEST_QUEUE}  node_number=${0}
    ${exist}=  Queue Exist  ${TEST_VHOST}  ${TEST_QUEUE}
    Should Be True  ${exist}

Check Cluster
    [Arguments]  ${replicas}
    ${alive}=  Is Rabbit Alive
    Should Be True  ${alive}

    ${alive}=  Is Cluster Alive  ${replicas}
    Should Be True  ${alive}

Wait For RabbitMQ Pods Ready
    [Arguments]  ${timeout}=5 min
    ${expected}=  Get Rabbitmq Replicas
    Wait Until Keyword Succeeds  ${timeout}  15 s  Check Rabbitmq Ready Replicas  ${expected}

Check Rabbitmq Ready Replicas
    [Arguments]  ${expected}
    ${ready}=  Get Rabbitmq Ready Replicas
    Should Be Equal As Integers  ${expected}  ${ready}

Delete And Check Queue
    NCRabbitMQLibrary.Delete Queue  ${TEST_VHOST}  ${TEST_QUEUE}
    Wait Until Keyword Succeeds  30s  2s  Queue Should Not Exist

Queue Should Not Exist
    ${exist}=  Queue Exist  ${TEST_VHOST}  ${TEST_QUEUE}
    Should Not Be True  ${exist}

Set Replicas
    [Arguments]  ${count}
    Set Stateful Set Replicas  rmqlocal  ${count}
    ${number}=  Get Rabbitmq Ready Replicas
    Should Be Equal As Integers  ${count}  ${number}

Change Rabbitmq Password With Function
    [Arguments]  ${pod_name}  ${password}
    FOR  ${i}  IN RANGE  30
        ${secret}=  Get Secret  rabbitmq-default-secret  ${NAMESPACE}
        ${username}=  Get User From Secret  ${secret}
        # The exec can raise when the pod is gone or restarting (e.g. the
        # operator credentials rollout is in progress); treat such a failure
        # as a retryable error instead of crashing the whole keyword.
        ${status}  ${result}  ${error}=  Run Keyword And Ignore Error  Execute Command In Pod  ${pod_name}  ${NAMESPACE}
        ...  change_password ${username} ${password}
        ${error}=  Normalize Exec Stderr  ${error}
        Log  status: ${status} result: ${result} error: ${error}
        ${ok}=  Run Keyword And Return Status  Should Be Empty  ${error}
        Exit For Loop If  ${status} and ${ok}
        ${down}=  Run Keyword And Return Status  Password Change Can Be Retried  ${status}  ${error}
        Should Be True  ${down}  'change_password failed with a non-retryable error: ${error}'
        Sleep  10s
    END
    Should Be Empty  ${error}
    Sleep  10s

Password Change Can Be Retried
    [Arguments]  ${status}  ${error}
    # The exec raised without any output when the pod was down or replaced at
    # the moment of the exec; there is nothing to analyze, just wait for the
    # pod to come back.
    Return From Keyword If  not ${status} and '${error}' == '${EMPTY}'
    # States in which the pod/cluster cannot serve the change yet: the pod is
    # restarted by the credentials rollout, the node app is stopped, the node
    # is still joining the cluster, the pod env carries stale credentials, or
    # the Kubernetes API failed transiently.
    @{markers}=  Create List
    ...  not running
    ...  app to be running
    ...  start_app
    ...  unable to perform an operation on node
    ...  waiting to start
    ...  not found
    ...  has been modified
    ...  does not exist
    ...  none type
    ...  connection
    ...  timed out
    ...  refused
    ...  unable to connect
    ...  not authorized
    ${matched}=  Evaluate  any(marker in $error.lower() for marker in $markers)
    Should Be True  ${matched}  'unrecognized error, expected a retryable one: ${error}'

Get First Rabbit Pod
    ${rabbit_pods}=  Get Pods  ${NAMESPACE}
    ${pod_names}=  Get Pods By Mask  ${rabbit_pods}  rmqlocal
    RETURN  ${pod_names[0]}

Get Rabbit Replicas From Single Stateful Set
    [Arguments]  ${stateful_set_names}
    ${stateful_set_names}=  Set Variable  ${stateful_set_names[0]}
    ${replicas}=  Get Stateful Set Replicas Count  ${stateful_set_names}  ${NAMESPACE}
    RETURN  ${replicas}
