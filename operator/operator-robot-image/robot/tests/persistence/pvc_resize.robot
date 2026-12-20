*** Settings ***
Documentation   PVC resize scenarios that are reversible: a rejected shrink and an unchanged size.
...             Grow scenarios are not automated: volumes cannot be shrunk back, so a grow would
...             permanently diverge the volumes and the CR from the Helm values.
...             The test Role has no access to PersistentVolumeClaims, so the data volume size is
...             checked through the filesystem mounted at /var/lib/rabbitmq inside each pod.

Resource        ../keywords.robot
Suite Setup     Prepare PVC Resize Suite
Suite Teardown  Cleanup Test Data

*** Variables ***
${SHRINK_STORAGE}           1Mi
${SHRINK_MESSAGE_PREFIX}    PVC shrinking is forbidden, current PVC size is

*** Keywords ***
Prepare PVC Resize Suite
    ${reason}=  Get Pvc Resize Skip Reason
    Skip If  '${reason}' != '${EMPTY}'  ${reason}
    Get All Rabbit Pods
    Wait For RabbitMQ Pods Ready
    ${storage}=  Get Rabbitmq Storage
    Set Suite Variable  ${ORIGINAL_STORAGE}  ${storage}

Create Test Data
    ${r}=  Create Test User And Vhost  ${TEST_USER}  ${TEST_PASSWORD}  ${TEST_VHOST}
    # Creation of a vhost takes some time
    Sleep  15s
    Create And Check Queue
    Publish Msg  ${TEST_VHOST}  ${TEST_QUEUE}

Check Test Data
    ${exist}=  Queue Exist  ${TEST_VHOST}  ${TEST_QUEUE}
    Should Be True  ${exist}
    ${msg}=  Get Msg  ${TEST_VHOST}  ${TEST_QUEUE}
    ${queue}=  Get Queue From Msg  ${msg}
    Should Be Equal  ${queue}  ${TEST_QUEUE}

Apply Storage And Wait For Reconcile
    [Arguments]  ${storage}
    Reset Reconcile Watch
    Set Rabbitmq Storage  ${storage}
    ${result}=  Wait Until Keyword Succeeds  25 min  5 s  Reconcile Finished
    RETURN  ${result}

Restore Original Storage
    ${current}=  Get Rabbitmq Storage
    IF  '${current}' != '${ORIGINAL_STORAGE}'
        ${result}=  Apply Storage And Wait For Reconcile  ${ORIGINAL_STORAGE}
        Should Be Equal  ${result}  Successful
    END
    Wait For RabbitMQ Pods Ready  20 min

*** Test Cases ***
Test Storage Shrink Is Rejected
    [Tags]  pvc_resize  persistence
    Create Test Data
    ${pods_before}=  Get Rabbit Pods State
    ${sizes_before}=  Get Data Volume Sizes  ${pod_names}

    Set Rabbitmq Storage  ${SHRINK_STORAGE}
    ${message}=  Wait Until Keyword Succeeds  5 min  5 s
    ...  Get Failed Condition Message  ${SHRINK_MESSAGE_PREFIX}
    Should End With  ${message}  , desired is ${SHRINK_STORAGE}

    ${sizes_after}=  Get Data Volume Sizes  ${pod_names}
    Should Be Equal  ${sizes_before}  ${sizes_after}
    ${pods_after}=  Get Rabbit Pods State
    Should Be Equal  ${pods_before}  ${pods_after}
    Check Test Data

    [Teardown]  Run Keywords  Restore Original Storage  AND  Cleanup Test Data

Test Unchanged Storage Does Not Touch Volumes Or Pods
    [Tags]  pvc_resize  persistence
    ${auto_reboot}=  Is Auto Reboot Enabled
    Skip If  ${auto_reboot}  rabbitmq.auto_reboot restarts pods on every CR change
    ${same_size}=  Equivalent Storage  ${ORIGINAL_STORAGE}
    Skip If  '${same_size}' == '${EMPTY}'  storage ${ORIGINAL_STORAGE} has no binary suffix to rewrite
    ${pods_before}=  Get Rabbit Pods State
    ${sizes_before}=  Get Data Volume Sizes  ${pod_names}

    # The same size written differently is a CR change but not a storage change
    ${result}=  Apply Storage And Wait For Reconcile  ${same_size}
    Should Be Equal  ${result}  Successful

    ${sizes_after}=  Get Data Volume Sizes  ${pod_names}
    Should Be Equal  ${sizes_before}  ${sizes_after}
    ${pods_after}=  Get Rabbit Pods State
    Should Be Equal  ${pods_before}  ${pods_after}

    [Teardown]  Restore Original Storage
